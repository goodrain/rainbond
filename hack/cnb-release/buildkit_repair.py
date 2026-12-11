#!/usr/bin/env python3
"""Build only the audited native BuildKit 0.35.1 security derivative."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import struct
import subprocess
import tarfile
import time
import zlib
import urllib.request
import uuid

HERE = Path(__file__).resolve().parent
BASE_IMAGE = 'docker.io/moby/buildkit@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c'
RECIPE_VERSION = '0.35.1-rainbond.1'
# This is a single reviewed repair, never an arbitrary upstream patch framework.
RECIPE_CANONICAL_SHA256 = '735d4dc571f313dd6a37cab21fc46da3cddb192c7e0210005e73cfe7c025d6d7'
BINARIES = {
    'buildkitd': ('buildkit', './cmd/buildkitd'),
    'buildkit-runc': ('runc', './'),
    'buildkit-cni-bridge': ('cni', './plugins/main/bridge'),
    'buildkit-cni-firewall': ('cni', './plugins/meta/firewall'),
    'buildkit-cni-host-local': ('cni', './plugins/ipam/host-local'),
    'buildkit-cni-loopback': ('cni', './plugins/main/loopback'),
}
COMPILER = re.compile(r'docker\.io/library/golang:1\.27\.5-alpine3\.24@sha256:[0-9a-f]{64}')
TARGET = re.compile(r'(?:localhost|[a-z0-9][a-z0-9.-]*\.[a-z0-9.-]+|127\.0\.0\.1)(?::[0-9]{1,5})?/[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def validate_recipe(recipe):
    if sha256(json.dumps(recipe, sort_keys=True, separators=(',', ':')).encode()) != RECIPE_CANONICAL_SHA256:
        raise ValueError('unsupported or modified BuildKit remediation recipe')
    return True


def load_recipe():
    recipe = json.loads((HERE / 'buildkit-remediation.json').read_text())
    validate_recipe(recipe)
    return recipe


def native_architecture():
    machine = platform.machine().lower()
    if platform.system() != 'Linux' or machine not in ('x86_64', 'aarch64', 'arm64'):
        raise ValueError('BuildKit repair requires a native Linux amd64/arm64 runner')
    return 'amd64' if machine == 'x86_64' else 'arm64'


def checked(command, *, env=None, cwd=None, timeout=1800):
    result = subprocess.run([str(x) for x in command], env=env, cwd=cwd,
                            text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(Path(str(command[0])).name + ' failed: ' + result.stderr[-12000:])
    return result.stdout


def verify_module(actual, expected):
    keys = {'Path': 'path', 'Version': 'version', 'Sum': 'sum', 'GoModSum': 'go_mod_sum'}
    if not isinstance(actual, dict) or actual.get('Error') or any(actual.get(a) != expected[e] for a, e in keys.items()):
        raise ValueError('Go module download does not match both locked checksum records')
    return True


MODULE_VERIFIER = '''package main
import("encoding/json";"os")
func main(){b,e:=os.ReadFile(os.Args[1]);if e!=nil{panic(e)};var m map[string]any;if e=json.Unmarshal(b,&m);e!=nil{panic(e)}
for i,k:=range []string{"Path","Version","Sum","GoModSum"}{if m[k]!=os.Args[i+2]{panic("module checksum mismatch: "+k)}};if m["Error"]!=nil{panic("module download error")}}
'''


def module_report_commands(name):
    if name == 'cni':
        # Module graph reporting may add sums. Keep those writes outside the unchanged CNI checkout.
        return ['test -z "$(git status --porcelain)"',
                'cp go.mod /out/evidence/cni-report.mod', 'cp go.sum /out/evidence/cni-report.sum',
                'go list -m -mod=mod -modfile=/out/evidence/cni-report.mod -json all > /out/evidence/cni-modules.json',
                'cmp go.mod /out/evidence/cni-report.mod', 'test -z "$(git status --porcelain)"']
    return ['go list -m -mod=mod -json all > /out/evidence/' + name + '-modules.json']


def compiler_script(recipe):
    validate_recipe(recipe)
    lines = ['#!/bin/sh', 'set -eu', 'export GOTOOLCHAIN=local GOWORK=off GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org',
             'unset GONOSUMDB GOPRIVATE GONOPROXY GOFLAGS',
             'test "$(go env GOVERSION)" = go1.27.5',
             'test "$(go env GOHOSTOS)" = linux', 'test "$(go env GOHOSTARCH)" = "$REPAIR_ARCH"',
             'mkdir -p /out/bin /out/evidence', 'go version > /out/evidence/compiler.txt',
             'go env -json > /out/evidence/go-env.json',
             'cp /lib/apk/db/installed /out/evidence/compiler-apk-installed']
    for name, source in recipe['sources'].items():
        lines += ['cd /src/' + name, 'test "$(git rev-parse HEAD)" = ' + source['commit'],
                  'test "$(git rev-parse refs/tags/' + source['tag'] + '^{commit})" = ' + source['commit'],
                  'git rev-parse refs/tags/' + source['tag'] + '^{commit} > /out/evidence/' + name + '-source-tag-commit.txt',
                  'test -z "$(git status --porcelain)"',
                  'git rev-parse HEAD^{tree} > /out/evidence/' + name + '-source-tree.txt']
        module = recipe['modules'].get(name)
        if module:
            spec = module['path'] + '@' + module['version']
            output = '/out/evidence/' + name + '-module.json'
            args = [module[k] for k in ('path', 'version', 'sum', 'go_mod_sum')]
            lines += ['go mod download -json ' + shlex.quote(spec) + ' > ' + output,
                      'CGO_ENABLED=0 go run /tools/verify.go ' + output + ' ' + ' '.join(shlex.quote(x) for x in args),
                      'go mod edit -require=' + spec, 'go mod tidy', 'go mod verify', 'go mod vendor']
        lines += module_report_commands(name)
        lines += ['git diff --binary -- go.mod go.sum vendor > /out/evidence/' + name + '-patch.diff',
                  'git status --porcelain > /out/evidence/' + name + '-status.txt',
                  'cp go.mod /out/evidence/' + name + '-go.mod', 'cp go.sum /out/evidence/' + name + '-go.sum',
                  'tar -cf /out/evidence/' + name + '-vendor.tar vendor']
        for binary, (owner, package) in BINARIES.items():
            if owner != name:
                continue
            if name == 'buildkit':
                flags = '-X github.com/moby/buildkit/version.Version=v0.35.1-rainbond.1 -X github.com/moby/buildkit/version.Revision=' + source['commit'] + " -X github.com/moby/buildkit/version.Package=github.com/moby/buildkit -extldflags '-static'"
                tags = 'osusergo netgo static_build seccomp grpcnotrace'
            elif name == 'runc':
                flags = '-extldflags -static -X main.gitCommit=' + source['commit'] + ' -X main.extraVersion=rainbond.1'
                tags = 'apparmor seccomp netgo cgo static_build osusergo'
            else:
                flags = '-extldflags -static -X github.com/containernetworking/plugins/pkg/utils/buildversion.BuildVersion=v1.9.1'
                tags = ''
            lines += ['CGO_ENABLED=' + ('1' if name == 'runc' else '0')
                      + ' go build -mod=vendor -ldflags ' + shlex.quote(flags)
                      + (' -tags ' + shlex.quote(tags) if tags else '')
                      + ' -o /out/bin/' + binary + ' ' + package,
                      'go version -m /out/bin/' + binary + ' > /out/evidence/' + binary + '-buildinfo.txt']
    return '\n'.join(lines) + '\n'


def final_dockerfile(recipe, architecture):
    validate_recipe(recipe)
    if architecture not in ('amd64', 'arm64'):
        raise ValueError('unsupported repair architecture')
    lines = ['FROM ' + BASE_IMAGE]
    for binary in BINARIES:
        lines += ['COPY bin/' + binary + ' /usr/bin/' + binary]
    lines += ['COPY apks/ /tmp/cnb-repair-apks/',
              'RUN cd /tmp/cnb-repair-apks && sha256sum -c SHA256SUMS && apk add --no-network --upgrade ./*.apk && rm -rf /tmp/cnb-repair-apks']
    return '\n'.join(lines) + '\n'


def elf_architecture(path):
    with Path(path).open('rb') as stream:
        data = stream.read(64)
        if len(data) != 64 or data[:6] != b'\x7fELF\x02\x01':
            raise ValueError('repair binary must be a native 64-bit little-endian ELF')
        machine = struct.unpack_from('<H', data, 18)[0]
        architecture = {62: 'amd64', 183: 'arm64'}.get(machine)
        if architecture is None:
            raise ValueError('unsupported ELF architecture')
        offset = struct.unpack_from('<Q', data, 32)[0]
        size, count = struct.unpack_from('<HH', data, 54)
        if count and (size != 56 or count > 4096):
            raise ValueError('invalid ELF program header table')
        stream.seek(offset)
        for _ in range(count):
            entry = stream.read(size)
            if len(entry) != size:
                raise ValueError('truncated ELF program headers')
            if struct.unpack_from('<I', entry)[0] == 3:
                raise ValueError('repair binary must be static without an ELF interpreter')
    return architecture


def verify_buildinfo(info, name, architecture, recipe):
    source = BINARIES[name][0]
    fields = [line.strip().split('\t') for line in info.splitlines()[1:]]
    settings = {parts[1].split('=', 1)[0]: parts[1].split('=', 1)[1]
                for parts in fields if len(parts) == 2 and parts[0] == 'build' and '=' in parts[1]}
    if (': go1.27.5\n' not in info or settings.get('GOOS') != 'linux' or settings.get('GOARCH') != architecture
            or settings.get('CGO_ENABLED') != ('1' if source == 'runc' else '0')
            or settings.get('vcs.revision') != recipe['sources'][source]['commit']
            or settings.get('vcs.modified') != ('false' if source == 'cni' else 'true')):
        first = info.splitlines()[0] if info.splitlines() else ''
        compiler = first.rsplit(': ', 1)[-1]
        if not re.fullmatch(r'go[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[a-z]+[0-9]+)?', compiler):compiler = 'unrecognized'
        actual = {'go_header': compiler, **{key: settings.get(key) for key in
                  ('GOOS', 'GOARCH', 'CGO_ENABLED', 'vcs.revision', 'vcs.modified')}}
        expected = {'go_header': 'go1.27.5', 'GOOS': 'linux', 'GOARCH': architecture,
                    'CGO_ENABLED': '1' if source == 'runc' else '0',
                    'vcs.revision': recipe['sources'][source]['commit'],
                    'vcs.modified': 'false' if source == 'cni' else 'true'}
        raise ValueError('rebuilt binary compiler/source/native build differs from the locked repair: '
                         + json.dumps({'name': name, 'actual': actual, 'expected': expected}, sort_keys=True))
    main_module = {'buildkit': 'github.com/moby/buildkit', 'runc': 'github.com/opencontainers/runc',
                   'cni': 'github.com/containernetworking/plugins'}[source]
    expected_version = recipe['sources'][source]['tag'] + ('' if source == 'cni' else '+dirty')
    main_records = [parts for parts in fields if parts and parts[0] == 'mod']
    if len(main_records) != 1 or main_records[0][1:3] != [main_module, expected_version]:
        raise ValueError('rebuilt binary main module version differs from the verified official tag: '
                         + json.dumps({'name': name, 'expected_module': main_module, 'expected_version': expected_version,
                                       'actual_module_records': main_records}, sort_keys=True))
    expected_tags = {'runc': {'apparmor', 'seccomp', 'netgo', 'cgo', 'static_build', 'osusergo'},
                     'buildkit': {'osusergo', 'netgo', 'static_build', 'seccomp', 'grpcnotrace'}}
    if source in expected_tags and set(settings.get('-tags', '').strip('"').replace(',', ' ').split()) != expected_tags[source]:
        raise ValueError('rebuilt binary does not retain the required security/features build tags')
    module = recipe['modules'].get(source)
    if module:
        matches = [parts for parts in fields if len(parts) >= 3 and parts[:2] == ['dep', module['path']]]
        if len(matches) != 1 or matches[0][2] != module['version'] or any(parts[0] == '=>' for parts in fields):
            raise ValueError('rebuilt binary did not link the exact repaired module')
        # Vendor builds normally omit module sums from buildinfo; a present sum must agree.
        if len(matches[0]) > 3 and matches[0][3] and matches[0][3] != module['sum']:
            raise ValueError('rebuilt binary module checksum differs from the fixed module')
    return True


def _cleanup(command, environment):
    # Unique resources only. Best effort cleanup must not hide a failed build.
    try:
        subprocess.run([str(x) for x in command], env=environment, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _export_local(image, destination, environment):
    container = None
    try:
        container = checked(['docker', 'create', '--entrypoint', '/bin/true', image], env=environment).strip()
        checked(['docker', 'export', '--output', destination, container], env=environment)
    finally:
        if container:
            _cleanup(['docker', 'rm', '--volumes', container], environment)


def _name(name):
    value = name.removeprefix('./').lstrip('/')
    if '..' in PurePosixPath(value).parts:
        raise ValueError('unsafe image archive path')
    return value.rstrip('/')


def rootfs_inventory(archive):
    result = {}
    with tarfile.open(archive, 'r|*') as stream:
        for member in stream:
            name = _name(member.name)
            if not name or member.isdir():
                continue
            if name in result:
                raise ValueError('duplicate rootfs inventory path')
            item = {'mode': member.mode, 'uid': member.uid, 'gid': member.gid}
            if member.isfile():
                digest = hashlib.sha256()
                file = stream.extractfile(member)
                for chunk in iter(lambda: file.read(1024 * 1024), b''):
                    digest.update(chunk)
                item.update(type='file', sha256=digest.hexdigest())
            elif member.issym() or member.islnk():
                item.update(type='symlink' if member.issym() else 'hardlink', link=member.linkname)
            else:
                item.update(type=str(member.type), device=[member.devmajor, member.devminor])
            result[name] = item
    return result


# The fixed signed BusyBox post-upgrade script calls addgroup/adduser. BusyBox
# update_passwd.c creates only these known account backups by linking the original.
ACCOUNT_BACKUPS = {'etc/group-': 'etc/group', 'etc/passwd-': 'etc/passwd', 'etc/shadow-': 'etc/shadow'}


def account_backup_relations(before, after):
    return {backup: {'original': original, 'sha256': before[original]['sha256']}
            for backup, original in ACCOUNT_BACKUPS.items()
            if backup not in before and before.get(original, {}).get('type') == 'file'
            and after.get(original) == before[original] and after.get(backup) == before[original]}


def verify_preserved(before, after, allowed, effects=None):
    backups = account_backup_relations(before, after)
    verified = set()
    if effects is not None:
        if (not isinstance(effects, _PostinstallEffects) or effects.before_sha256 != sha256(json.dumps(before, sort_keys=True).encode())
                or effects.after_sha256 != sha256(json.dumps(after, sort_keys=True).encode())):
            raise ValueError('post-install effects do not match the actual verified rootfs inventories')
        verified = set(effects.paths)
    changed = {name for name in set(before) | set(after) if before.get(name) != after.get(name)}
    account_changes = (changed & set(ACCOUNT_BACKUPS.values())) - verified
    unexpected = (changed - set(allowed) - set(backups) - verified) | account_changes
    if unexpected:
        def safe(item):
            if item is None:return None
            return {key: item[key] for key in ('type', 'mode', 'uid', 'gid', 'sha256') if key in item}
        # Report every mismatch together, using inventory metadata and hashes only.
        diagnostics = {'unexpected_paths': [{'path': name, 'before': safe(before.get(name)), 'after': safe(after.get(name))}
                                           for name in sorted(unexpected)], 'verified_account_backups': backups}
        raise ValueError('repair changed files outside the permitted payload: ' + json.dumps(diagnostics, sort_keys=True))
    return True



def verify_account_changes(before, after, first_day, last_day):
    """Validate the fixed BusyBox -S/-D klogd creation without exposing account fields."""
    names = ('etc/group', 'etc/passwd', 'etc/shadow')
    if any(not before.get(name, b'').endswith(b'\n') for name in names):
        raise ValueError('original account databases must be complete newline-terminated records')
    if any(line.split(b':', 1)[0] == b'klogd' for name in names for line in before[name].splitlines()):
        raise ValueError('audited base unexpectedly already contains the service identity')
    try:
        gids = {int(line.split(b':')[2]) for line in before['etc/group'].splitlines()}
        uids = {int(line.split(b':')[2]) for line in before['etc/passwd'].splitlines()}
        uid = next(value for value in range(100, 1000) if value not in uids)
        gid = next(value for value in range(100, 1000) if value not in gids)
    except (ValueError, IndexError, StopIteration):
        raise ValueError('invalid original system account allocation') from None
    # Fixed base + BusyBox CONFIG_FIRST_SYSTEM_ID=100, ascending first-free allocation.
    if uid != 100 or gid != 101:
        raise ValueError('service identity allocation differs from the audited base and signed BusyBox behavior')
    group = before['etc/group'] + b'klogd:x:101:klogd\n'
    group_intermediate = before['etc/group'] + b'klogd:x:101:\n'
    passwd = before['etc/passwd'] + b'klogd:x:100:101:klogd:/dev/null:/sbin/nologin\n'
    if (after.get('etc/group') != group or after.get('etc/group-') != group_intermediate
            or after.get('etc/passwd') != passwd or after.get('etc/passwd-') != before['etc/passwd']
            or after.get('etc/shadow-') != before['etc/shadow']):
        raise ValueError('account update must preserve every old byte and exactly the signed two-stage klogd addition/backups')
    shadow = after.get('etc/shadow', b'')
    if not shadow.startswith(before['etc/shadow']):
        raise ValueError('existing shadow records changed during the signed account addition')
    addition = shadow[len(before['etc/shadow']):]
    fields = addition.rstrip(b'\n').split(b':')
    if (not addition.endswith(b'\n') or addition.count(b'\n') != 1 or len(fields) != 9
            or fields[:2] != [b'klogd', b'!'] or not fields[2].isdigit()
            or fields[3:] != [b'0', b'99999', b'7', b'', b'', b'']
            or last_day < first_day or last_day - first_day > 1 or not first_day <= int(fields[2]) <= last_day):
        raise ValueError('new service shadow record must be locked with exactly the signed policy and build date')
    return {'service_account': {'name': 'klogd', 'uid': uid, 'gid': gid, 'home': '/dev/null',
                               'shell': '/sbin/nologin', 'locked': True},
            'account_backups': {'etc/group-': {'original': 'etc/group', 'relation': 'original-plus-new-group-before-membership', 'sha256': sha256(group_intermediate)},
                                'etc/passwd-': {'original': 'etc/passwd', 'relation': 'original-bytes', 'sha256': sha256(before['etc/passwd'])},
                                'etc/shadow-': {'original': 'etc/shadow', 'relation': 'original-bytes', 'sha256': sha256(before['etc/shadow'])}}}


# Byte-for-byte repository configuration in the audited official base. With
# --no-network, apk-tools 3.0.9 reports ENOENT for these uncached indexes only.
AUDITED_REPOSITORIES = ('https://dl-cdn.alpinelinux.org/alpine/v3.24/main',
                        'https://dl-cdn.alpinelinux.org/alpine/v3.24/community')


def offline_cache_warnings(architecture):
    if architecture not in ('x86_64', 'aarch64'):raise ValueError('unexpected APK repository architecture')
    return {'WARNING: opening from cache ' + repository + '/' + architecture
            + '/APKINDEX.tar.gz: No such file or directory' for repository in AUDITED_REPOSITORIES}


def _script_log_line(line):
    # package.c indents package-phase scripts; top-level trigger messages are not indented.
    return line[2:] if line == '  Executing busybox-1.37.0-r32.post-upgrade' else line


def apk_log_diagnostic(before, after, packages, installed_before, architecture, package_count):
    """Describe only recognized public package fields; hash every unknown log/token."""
    suffix = after[len(before):] if after.startswith(before) else b''
    lines = [line for line in suffix.decode('utf-8', errors='replace').splitlines() if line]
    filenames = {row['package'] + '-' + row['version'] + '.apk' for row in packages}
    versions = {row['package']: (installed_before[row['package']]['version'], row['version']) for row in packages}
    scripts = {row['package'] + '-' + row['version'] + '.' + phase: (row['package'], row['version'], phase)
               for row in packages for phase in ('pre-upgrade', 'post-upgrade', 'post-install', 'trigger')}
    entries = []
    for number, original in enumerate(lines[:32]):
        line = _script_log_line(re.sub(r'\x1b\[[0-9;]*m', '', original))
        entry = {'line': number, 'bytes': len(original.encode()), 'ansi_removed': line != original}
        command = re.fullmatch(r'Running `(.*)` at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', line)
        tool = re.fullmatch(r'apk-tools ([0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:-r[0-9]{1,4})?), compiled for (x86_64|aarch64)\.', line)
        upgrade = re.fullmatch(r'\(\s*([0-9]{1,4})/([0-9]{1,4})\) (Upgrading|Installing|Reinstalling) ([a-z0-9_-]+) \(([^ ]+) -> ([^ ]+)\)', line)
        summary = re.fullmatch(r'OK: ([0-9]+(?:\.[0-9]+)?) (B|KiB|MiB|GiB) in ([0-9]{1,6}) packages', line)
        if command:
            try:arguments = shlex.split(command[1])
            except ValueError:arguments = []
            safe_arguments = []
            for value in arguments[:16]:
                basename = value.rsplit('/', 1)[-1]
                if value in ('apk', 'add', '--no-network', '--upgrade'):
                    safe_arguments.append(value)
                elif basename in filenames:
                    prefix = 'bare' if value == basename else 'relative' if value == './' + basename else 'fixed-apk-dir' if value == '/tmp/cnb-repair-apks/' + basename else 'other-prefix-redacted'
                    safe_arguments.append({'apk_file': basename, 'path_kind': prefix})
                else:safe_arguments.append({'unknown_argument_sha256': sha256(value.encode()), 'bytes': len(value.encode())})
            entry.update(kind='command', timestamp=command[2], arguments=safe_arguments, argument_count=len(arguments))
        elif line in offline_cache_warnings(architecture):entry.update(kind='offline-cache-warning', errno='ENOENT', local_only=True)
        elif tool:entry.update(kind='apk-tools', version=tool[1], architecture=tool[2])
        elif upgrade and upgrade[4] in versions and (upgrade[5], upgrade[6]) == versions[upgrade[4]]:
            entry.update(kind='package', index=int(upgrade[1]), total=int(upgrade[2]), operation=upgrade[3],
                         package=upgrade[4], before_version=upgrade[5], after_version=upgrade[6])
        elif line.startswith('Executing ') and line[len('Executing '):] in scripts:
            name, version, phase = scripts[line[len('Executing '):]]
            entry.update(kind='script', package=name, version=version, phase=phase)
        elif summary:entry.update(kind='summary', installed_size=summary[1], unit=summary[2], package_count=int(summary[3]))
        else:entry.update(kind='unrecognized-redacted', sha256=sha256(original.encode()))
        if len(json.dumps(entries + [entry])) > 11000:break
        entries.append(entry)
    return {'old_log_prefix_unchanged': after.startswith(before), 'suffix_bytes': len(suffix),
            'suffix_sha256': sha256(suffix), 'nonempty_line_count': len(lines), 'truncated': len(entries) != len(lines),
            'expected_tool_version': installed_before['apk-tools']['version'], 'expected_architecture': architecture,
            'expected_package_count': package_count, 'suffix_metadata': entries}


def verify_apk_log(before, after, packages, installed_before, architecture, package_count):
    if not after.startswith(before):raise ValueError('existing APK log bytes changed')
    lines = [line for line in after[len(before):].decode().splitlines() if line]
    expected_warnings = offline_cache_warnings(architecture)
    warnings = [line for line in lines if line in expected_warnings]
    if len(warnings) != len(set(warnings)):
        raise ValueError('duplicate repository cache warning is not one local package transaction')
    lines = [_script_log_line(line) for line in lines if line not in expected_warnings]
    arguments = ' '.join('./' + row['package'] + '-' + row['version'] + '.apk' for row in sorted(packages, key=lambda row: row['package']))
    command = 'Running `apk add --no-network --upgrade ' + arguments + '` at '
    if (len(lines) != 11 or not re.fullmatch(re.escape(command) + r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}', lines[0])
            or lines[1] != 'apk-tools ' + installed_before['apk-tools']['version'] + ', compiled for ' + architecture + '.'
            or not re.fullmatch(r'OK: \d+(?:\.\d+)? (?:B|KiB|MiB|GiB) in ' + str(package_count) + r' packages', lines[-1])):
        raise ValueError('APK log must contain only the exact local six-package transaction and package-count summary: '
                         + json.dumps(apk_log_diagnostic(before, after, packages, installed_before, architecture, package_count), sort_keys=True))
    expected = {(row['package'], installed_before[row['package']]['version'], row['version']) for row in packages}
    upgrades = []; executions = []
    for line in lines[2:-1]:
        match = re.fullmatch(r'\(\s*(\d+)/6\) Upgrading ([a-z0-9_-]+) \(([^ ]+) -> ([^ ]+)\)', line)
        if match:upgrades.append((int(match[1]), match[2], match[3], match[4]))
        else:executions.append(line)
    if ([row[0] for row in upgrades] != list(range(1, 7)) or {row[1:] for row in upgrades} != expected
            or executions != ['Executing busybox-1.37.0-r32.post-upgrade', 'Executing busybox-1.37.0-r32.trigger']):
        raise ValueError('APK log reports an unapproved package operation or script execution: '
                         + json.dumps(apk_log_diagnostic(before, after, packages, installed_before, architecture, package_count), sort_keys=True))
    return {'upgraded_packages': sorted(row[0] for row in expected), 'log_sha256': sha256(after),
            'suffix_sha256': sha256(after[len(before):]), 'offline_cache_warnings': warnings}


def _fixed_files(archive, names):
    values = {}
    with tarfile.open(archive, 'r|*') as stream:
        for member in stream:
            name = _name(member.name)
            if name not in names:continue
            if name in values or not member.isfile() or member.size > 8 * 1024 * 1024:
                raise ValueError('invalid fixed post-install evidence file')
            values[name] = stream.extractfile(member).read()
    if set(values) != set(names):raise ValueError('fixed post-install evidence files are missing')
    return values


def _script_inventory(data):
    scripts = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
        for member in archive:
            if not member.isfile() or member.size > 1024 * 1024 or member.name in scripts:
                raise ValueError('invalid APK installed script database')
            scripts[member.name] = sha256(archive.extractfile(member).read())
    return scripts


def _package_architecture(package, native):
    # The fixed signed busybox-binsh artifact is the architecture-independent /bin/sh symlink subpackage.
    return 'noarch' if package['package'] == 'busybox-binsh' else native


def _apk_scripts(path, package, architecture):
    data = path.read_bytes()
    if sha256(data) != package['sha256']:raise ValueError('signed APK bytes changed before script verification')
    signature = zlib.decompressobj(31);signature.decompress(data)
    remaining = signature.unused_data
    control = zlib.decompressobj(31);contents = control.decompress(remaining)
    if not signature.eof or not control.eof:raise ValueError('invalid signed APK control archive')
    checksum = hashlib.sha1(remaining[:len(remaining) - len(control.unused_data)]).hexdigest()
    scripts = {};info = None
    with tarfile.open(fileobj=io.BytesIO(contents), mode='r:') as archive:
        for member in archive:
            if member.name == '.PKGINFO':info = archive.extractfile(member).read().decode()
            if member.name in ('.pre-install', '.post-install', '.pre-upgrade', '.post-upgrade', '.pre-deinstall', '.post-deinstall', '.trigger'):
                if not member.isfile():raise ValueError('signed APK script is not a regular file')
                name = package['package'] + '-' + package['version'] + '.X1' + checksum + member.name
                scripts[name] = sha256(archive.extractfile(member).read())
    metadata = dict(line.split(' = ', 1) for line in (info or '').splitlines() if ' = ' in line)
    if (metadata.get('pkgname') != package['package'] or metadata.get('pkgver') != package['version'] or metadata.get('arch') != _package_architecture(package, architecture)):
        raise ValueError('signed APK control identity differs from its fixed package')
    return scripts


class _PostinstallEffects:
    def __init__(self, before, after, public):
        self.before_sha256 = sha256(json.dumps(before, sort_keys=True).encode())
        self.after_sha256 = sha256(json.dumps(after, sort_keys=True).encode())
        self.public = public
        self.paths = frozenset(('etc/group', 'etc/passwd', 'etc/shadow', 'etc/group-', 'etc/passwd-', 'etc/shadow-',
                                'lib/apk/db/scripts.tar.gz', 'var/log/apk.log'))


def verify_postinstall(before_archive, after_archive, before, after, packages, apk_dir, architecture, first_day, last_day, evidence_dir=None):
    names = {'etc/group', 'etc/passwd', 'etc/shadow', 'lib/apk/db/scripts.tar.gz', 'lib/apk/db/installed', 'var/log/apk.log', 'etc/apk/repositories'}
    original = _fixed_files(before_archive, names)
    updated = _fixed_files(after_archive, names | set(ACCOUNT_BACKUPS))
    expected_repositories = ('\n'.join(AUDITED_REPOSITORIES) + '\n').encode()
    if original['etc/apk/repositories'] != expected_repositories or updated['etc/apk/repositories'] != expected_repositories:
        raise ValueError('offline repository warnings require the unchanged exact audited repository file')
    accounts = verify_account_changes(original, updated, first_day, last_day)
    for name in (*ACCOUNT_BACKUPS.values(), 'lib/apk/db/scripts.tar.gz', 'var/log/apk.log'):
        if before.get(name, {}).get('type') != 'file' or {key:value for key,value in before[name].items() if key != 'sha256'} != {key:value for key,value in after.get(name, {}).items() if key != 'sha256'}:
            raise ValueError('verified package post-install effect changed original owner, mode or file type')
    for backup, name in ACCOUNT_BACKUPS.items():
        expected = {**before[name], 'sha256': sha256(updated[backup])}
        if backup in before or after.get(backup) != expected:
            raise ValueError('signed account backup metadata differs from its original account database')
    installed_before = apk_inventory(original['lib/apk/db/installed'].decode())
    installed_after = apk_inventory(updated['lib/apk/db/installed'].decode())
    fixed = {row['package'] for row in packages}
    if (set(installed_before) != set(installed_after)
            or any(installed_after[name] != value for name,value in installed_before.items() if name not in fixed)):
        raise ValueError('APK transaction changed packages outside the exact six repairs')
    alpine_arch = 'x86_64' if architecture == 'amd64' else 'aarch64'
    expected_scripts = {}
    for package in packages:
        if installed_after.get(package['package'], {}).get('version') != package['version'] or installed_after[package['package']].get('architecture') != _package_architecture(package, alpine_arch):
            raise ValueError('APK installed database does not contain the exact six fixed native versions')
        expected_scripts.update(_apk_scripts(apk_dir / (package['package'] + '-' + package['version'] + '.apk'), package, alpine_arch))
    previous_scripts = _script_inventory(original['lib/apk/db/scripts.tar.gz'])
    for name, checksum in previous_scripts.items():
        if not any(name.startswith(row['package'] + '-' + installed_before[row['package']]['version'] + '.X1') for row in packages):
            expected_scripts[name] = checksum
    actual_scripts = _script_inventory(updated['lib/apk/db/scripts.tar.gz'])
    if actual_scripts != expected_scripts:
        raise ValueError('installed APK scripts differ from signed controls or unchanged original scripts: '
                         + json.dumps({'changed_script_names': sorted(name for name in set(expected_scripts) | set(actual_scripts) if expected_scripts.get(name) != actual_scripts.get(name))}))
    transaction = verify_apk_log(original['var/log/apk.log'], updated['var/log/apk.log'], packages, installed_before, alpine_arch, len(installed_after))
    if evidence_dir is not None:
        (Path(evidence_dir) / 'apk-upgrade.log').write_bytes(updated['var/log/apk.log'][len(original['var/log/apk.log']):])
    return _PostinstallEffects(before, after, {**accounts, 'apk_transaction': transaction, 'installed_script_sha256': actual_scripts})

def apk_inventory(text):
    result = {}
    for section in text.strip().split('\n\n'):
        fields = dict(line.split(':', 1) for line in section.splitlines() if ':' in line)
        if not fields:
            continue
        name = fields.get('P')
        if not name or not fields.get('V') or name in result:
            raise ValueError('invalid or duplicate APK installed package')
        result[name] = {'version': fields['V'], 'architecture': fields.get('A'), 'origin': fields.get('o')}
    return result


def _archive_data(archive, name):
    with tarfile.open(archive, 'r|*') as stream:
        for member in stream:
            if _name(member.name) == name:
                if not member.isfile() or member.size > 8 * 1024 * 1024:
                    raise ValueError('invalid bounded image package evidence')
                return stream.extractfile(member).read()
    raise ValueError('image package evidence is missing: ' + name)


def _apk_paths(path):
    # An APK v2 is concatenated signed/control/data gzip+tar streams.
    with tarfile.open(path, 'r:gz', ignore_zeros=True) as archive:
        return {_name(m.name) for m in archive if not m.name.startswith('.') and not m.isdir()}


def _download(url, destination, expected):
    with urllib.request.urlopen(url, timeout=60) as response, destination.open('wb') as output:
        digest = hashlib.sha256()
        for chunk in iter(lambda: response.read(1024 * 1024), b''):
            output.write(chunk); digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError('download checksum mismatch for public repair artifact')


def _clone(source, destination, environment):
    checked(['git', 'init', destination], env=environment)
    checked(['git', '-C', destination, 'remote', 'add', 'origin', source['url']], env=environment)
    checked(['git', '-C', destination, '-c', 'core.hooksPath=/dev/null', 'fetch', '--depth=1', 'origin', source['commit']], env=environment)
    checked(['git', '-C', destination, '-c', 'core.hooksPath=/dev/null', 'checkout', '--detach', 'FETCH_HEAD'], env=environment)
    if checked(['git', '-C', destination, 'rev-parse', 'HEAD'], env=environment).strip() != source['commit']:
        raise ValueError('official source checkout differs from the locked commit')
    tag_ref = 'refs/tags/' + source['tag']
    checked(['git', '-C', destination, '-c', 'core.hooksPath=/dev/null', 'fetch', '--depth=1', 'origin', tag_ref + ':' + tag_ref], env=environment)
    if checked(['git', '-C', destination, 'rev-parse', tag_ref + '^{commit}'], env=environment).strip() != source['commit']:
        raise ValueError('official source tag does not peel to the exact locked commit')
    if checked(['git', '-C', destination, 'status', '--porcelain'], env=environment).strip():
        raise ValueError('official source checkout is dirty before applying the repair')


def _image_config(image, architecture, environment):
    result = json.loads(checked(['crane', 'config', '--platform', 'linux/' + architecture, image], env=environment))
    if result.get('os') != 'linux' or result.get('architecture') != architecture:
        raise ValueError('repair image does not contain the selected native architecture')
    return result


def build(lock, architecture, work_dir, target):
    recipe = load_recipe()
    metadata = lock.get('buildkit', {}) if isinstance(lock, dict) else {}
    repair = metadata.get('repair', {}) if isinstance(metadata, dict) else {}
    if (not isinstance(repair, dict) or metadata.get('image') != BASE_IMAGE or metadata.get('version') != '0.35.1'
            or repair.get('recipe_version') != RECIPE_VERSION
            or repair.get('recipe_sha256') != sha256((HERE / 'buildkit-remediation.json').read_bytes())
            or not isinstance(repair.get('go_image'), str) or not COMPILER.fullmatch(repair['go_image'])):
        raise ValueError('lock does not match the exact audited BuildKit repair and pinned compiler')
    if architecture not in ('amd64', 'arm64') or architecture != native_architecture():
        raise ValueError('repair architecture must match the native Linux runner')
    if not isinstance(target, str) or not TARGET.fullmatch(target) or '..' in target or '//' in target:
        raise ValueError('repair requires an explicit valid registry/repository:tag target')
    work = Path(work_dir).resolve()
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise ValueError('repair work directory must be fresh and empty')
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    auth = work / 'auth'; auth.mkdir(mode=0o700); (auth / 'config.json').write_text('{"auths":{}}\n')
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(DOCKER_CONFIG=str(auth), GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
    _image_config(BASE_IMAGE, architecture, environment)
    _image_config(repair['go_image'], architecture, environment)
    context = work / 'compiler'; context.mkdir(); sources = context / 'src'; sources.mkdir()
    for name, source in recipe['sources'].items():
        _clone(source, sources / name, environment)
    tools = context / 'tools'; tools.mkdir(); (tools / 'verify.go').write_text(MODULE_VERIFIER)
    (tools / 'compile.sh').write_text(compiler_script(recipe))
    (context / 'Dockerfile').write_text('FROM ' + repair['go_image'] + '\n'
        'RUN apk add --no-cache ' + ' '.join(name + '=' + version for name, version in recipe['compiler_packages'].items()) + '\n'
        'COPY src/ /src/\nCOPY tools/ /tools/\nENV REPAIR_ARCH=' + architecture + '\nRUN /bin/sh /tools/compile.sh\n')
    compiler_target = 'cnb-buildkit-repair-compiler:' + uuid.uuid4().hex
    container = None
    output = work / 'compiled'; output.mkdir()
    try:
        checked(['docker', 'build', '--platform', 'linux/' + architecture, '--tag', compiler_target, context], env=environment, timeout=3600)
        container = checked(['docker', 'create', '--entrypoint', '/bin/true', compiler_target], env=environment).strip()
        checked(['docker', 'cp', container + ':/out/.', output], env=environment)
    finally:
        if container:
            _cleanup(['docker', 'rm', '--volumes', container], environment)
        _cleanup(['docker', 'image', 'rm', compiler_target], environment)
    evidence = output / 'evidence'
    compiler_packages = apk_inventory((evidence / 'compiler-apk-installed').read_text())
    for name, version in recipe['compiler_packages'].items():
        if compiler_packages.get(name, {}).get('version') != version:
            raise ValueError('compiler package differs from the pinned native build inputs')
    binaries = {}
    for name, (source, _) in BINARIES.items():
        file = output / 'bin' / name
        if file.is_symlink() or not file.is_file() or elf_architecture(file) != architecture:
            raise ValueError('rebuilt ELF does not match the native architecture')
        info = (evidence / (name + '-buildinfo.txt')).read_text()
        verify_buildinfo(info, name, architecture, recipe)
        binaries[name] = {'sha256': sha256(file.read_bytes()), 'architecture': architecture, 'buildinfo': info}
    source_evidence = {}
    for name, source in recipe['sources'].items():
        module = recipe['modules'].get(name)
        if module:
            verify_module(json.loads((evidence / (name + '-module.json')).read_text()), module)
        patch = (evidence / (name + '-patch.diff')).read_bytes()
        if (name == 'cni' and patch) or (name != 'cni' and not patch):
            raise ValueError('source repair did not match the exact intended changed/unchanged source boundary')
        source_evidence[name] = {**source, 'source_tree': (evidence / (name + '-source-tree.txt')).read_text().strip(),
                                'tag_commit': (evidence / (name + '-source-tag-commit.txt')).read_text().strip(),
                                'patch_sha256': sha256(patch), 'modules_sha256': sha256((evidence / (name + '-modules.json')).read_bytes()),
                                'vendor_sha256': sha256((evidence / (name + '-vendor.tar')).read_bytes()),
                                'status': (evidence / (name + '-status.txt')).read_text()}
    final_context = work / 'final'; final_context.mkdir()
    # Copy only the six known executable files; never the source or compiler evidence.
    import shutil
    shutil.copytree(output / 'bin', final_context / 'bin')
    apks = final_context / 'apks'; apks.mkdir(); allowed = {'usr/bin/' + x for x in BINARIES}
    checksums = []
    for package in recipe['apks'][architecture]:
        file = apks / (package['package'] + '-' + package['version'] + '.apk')
        _download(package['url'], file, package['sha256'])
        allowed.update(_apk_paths(file));checksums.append(package['sha256'] + '  ' + file.name)
    (apks / 'SHA256SUMS').write_text('\n'.join(checksums) + '\n')
    (final_context / 'Dockerfile').write_text(final_dockerfile(recipe, architecture))
    before_tar = work / 'base.tar'; after_tar = work / 'candidate.tar'
    checked(['docker', 'pull', '--platform', 'linux/' + architecture, BASE_IMAGE], env=environment)
    _export_local(BASE_IMAGE, before_tar, environment)
    before = rootfs_inventory(before_tar)
    apk_first_day = int(time.time() // 86400)
    checked(['docker', 'build', '--platform', 'linux/' + architecture, '--tag', target, final_context], env=environment, timeout=1800)
    apk_last_day = int(time.time() // 86400)
    # Use the same Docker exporter on both images so hardlink representation is comparable.
    local_config = checked(['docker', 'image', 'inspect', '--format', '{{.Id}}', target], env=environment).strip()
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', local_config):
        raise ValueError('local repair image has no immutable config identity')
    _export_local(local_config, after_tar, environment)
    after = rootfs_inventory(after_tar)
    allowed.update({'etc/apk/world', 'lib/apk/db/installed', 'lib/apk/db/triggers', 'lib/apk/db/lock'})
    effects = verify_postinstall(before_tar, after_tar, before, after, recipe['apks'][architecture], apks, architecture, apk_first_day, apk_last_day, work)
    verify_preserved(before, after, allowed, effects)
    installed = apk_inventory(_archive_data(after_tar, 'lib/apk/db/installed').decode())
    apk_arch = 'x86_64' if architecture == 'amd64' else 'aarch64'
    for package in recipe['apks'][architecture]:
        actual = installed.get(package['package'], {})
        if actual.get('version') != package['version'] or actual.get('architecture') != _package_architecture(package, apk_arch):
            raise ValueError('actual signed APK installation differs from the fixed recipe')
    for name, data in binaries.items():
        if after.get('usr/bin/' + name, {}).get('sha256') != data['sha256']:
            raise ValueError('final image does not contain the rebuilt binary')
    if checked(['docker', 'image', 'inspect', '--format', '{{.Id}}', target], env=environment).strip() != local_config:
        raise ValueError('local repair target changed after immutable rootfs verification')
    checked(['docker', 'push', target], env=environment)
    digest = checked(['crane', 'digest', target], env=environment).strip()
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('pushed repair image has no immutable digest')
    pinned = target.rsplit(':', 1)[0] + '@' + digest
    _image_config(pinned, architecture, environment)
    pushed_manifest = json.loads(checked(['crane', 'manifest', '--platform', 'linux/' + architecture, pinned], env=environment))
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', local_config) or pushed_manifest.get('config', {}).get('digest') != local_config:
        raise ValueError('pushed repair image differs from the locally verified candidate')
    result = {'schema_version': 1, 'recipe_version': RECIPE_VERSION, 'recipe_sha256': repair['recipe_sha256'],
              'base_image': BASE_IMAGE, 'image': pinned, 'architecture': architecture, 'target': target,
              'compiler_image': repair['go_image'], 'compiler': (evidence / 'compiler.txt').read_text().strip(),
              'compiler_apk_sha256': sha256((evidence / 'compiler-apk-installed').read_bytes()), 'compiler_packages': compiler_packages,
              'sources': source_evidence, 'binaries': binaries, 'apks': recipe['apks'][architecture],
              'installed_packages': installed, 'postinstall_effects': effects.public,
              'preserved_inventory_sha256': sha256(json.dumps(before, sort_keys=True).encode())}
    (work / 'metadata.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('lock', 'architecture', 'work-dir', 'target', 'output'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    result = build(json.loads(Path(args.lock).read_text()), args.architecture, args.work_dir, args.target)
    Path(args.output).write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
