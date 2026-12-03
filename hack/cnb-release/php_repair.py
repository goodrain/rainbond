#!/usr/bin/env python3
"""Rebuild only the exact audited amd64 PHP Builder buildpack layers."""
import argparse
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import subprocess
import tarfile
import urllib.request

HERE = Path(__file__).resolve().parent
BASE_IMAGE = 'docker.io/paketobuildpacks/builder-jammy-full@sha256:e10e6ff2b1fcc0ec42fcda9655c9e2f8e0aa6418f10adce6478cf2d827544728'
RECIPE_VERSION = 'php-jammy-rainbond.3'
RECIPE_CANONICAL_SHA256 = '4d108c0cd3547c4d95deffcd2d8485364a80ffa271e92c7d7a11b7cd5058ecf4'
LAYERS_LABEL = 'io.buildpacks.buildpack.layers'
COMPILER = re.compile(r'docker\.io/library/golang:1\.27\.4@sha256:[a-f0-9]{64}')
TARGET = re.compile(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+:[A-Za-z0-9_.-]+')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def file_sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def checked(command, *, environment=None, cwd=None, timeout=1800):
    result = subprocess.run([str(value) for value in command], env=environment, cwd=cwd,
                            text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(str(command[0]) + ' failed: ' + result.stderr[-12000:])
    return result.stdout.strip()


def load_recipe():
    recipe = json.loads((HERE / 'php-remediation.json').read_text())
    if (hashlib.sha256(canonical(recipe)).hexdigest() != RECIPE_CANONICAL_SHA256 or recipe['base_image'] != BASE_IMAGE
            or recipe['recipe_version'] != RECIPE_VERSION
            or len(recipe['targets']) != 37 or recipe['architecture'] != 'amd64'):
        raise ValueError('unsupported or modified audited PHP remediation recipe')
    return recipe


def select_targets(recipe, buildpacks=None):
    selected = [item for item in recipe['targets'] if not buildpacks or item['buildpack_id'] in buildpacks]
    if not selected or (buildpacks and set(buildpacks) != {item['buildpack_id'] for item in selected}):
        raise ValueError('requested buildpack is not in the exact audited PHP target set')
    for item in selected:
        if item['vcs_modified'] == 'true':
            audit = item.get('source_rebuild', {})
            if (item['buildpack_id'] != 'paketo-buildpacks/upx' or audit.get('kind') != 'official-source-derivative'
                    or audit.get('source_commit') != item['source_commit']
                    or audit.get('original_binary_sha256') != item['sha256']
                    or audit.get('original_vcs_modified') is not True
                    or audit.get('original_dirty_patch') != 'unavailable-not-recovered'
                    or set(audit.get('source_script_sha256', {})) != {'scripts/build.sh', 'scripts/package.sh'}
                    or not audit.get('linked_module_records') or not audit.get('build_settings')):
                raise ValueError('dirty UPX source requires the explicitly audited official-source derivative contract')
    return selected


def verify_upx_buildinfo(item, info, generated_default_godebug):
    audit = item['source_rebuild']
    dependencies = [line for line in info.splitlines() if line.startswith('\tdep\t')]
    settings = [line for line in info.splitlines() if line.startswith('\tbuild\t')]
    expected = audit['build_settings'] + ['\tbuild\tvcs.modified=false',
                                          '\tbuild\tDefaultGODEBUG=' + audit['candidate_default_godebug']]
    if (generated_default_godebug != audit['candidate_default_godebug']
            or dependencies != audit['linked_module_records'] or sorted(settings) != sorted(expected)):
        raise ValueError('UPX derivative must preserve the audited modules/flags and disclose its clean official source')


def verify_upx_source(item, source):
    audit = item['source_rebuild']
    expected = {**audit['source_script_sha256'], 'go.sum': audit['source_go_sum_sha256'],
                'buildpack.toml': audit['source_buildpack_sha256']}
    if any(file_sha(source / path) != checksum for path, checksum in expected.items()):
        raise ValueError('UPX official source scripts, metadata or module graph differs from its audited derivative lock')


def upx_smoke(item, source, output, compiler, environment):
    """Exercise the rebuilt BP using one SHA-locked artifact, with networking disabled."""
    audit = item['source_rebuild']
    dependency = audit['runtime_dependency']
    artifact = output / 'upx.tar.xz'
    with urllib.request.urlopen(dependency['uri'], timeout=60) as response:
        data = response.read(32 * 1024 * 1024 + 1)
    if len(data) > 32 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != dependency['sha256']:
        raise ValueError('UPX runtime artifact differs from the official buildpack dependency SHA256')
    artifact.write_bytes(data)
    smoke = output / 'smoke'; smoke.mkdir()
    bp = smoke / 'bp'; (bp / 'bin').mkdir(parents=True)
    metadata = (source / 'buildpack.toml').read_text().replace('{{.version}}', item['buildpack_version'])
    (bp / 'buildpack.toml').write_text(metadata)
    (bp / 'bin/run').write_bytes((output / 'run').read_bytes()); (bp / 'bin/run').chmod(0o755)
    for name in ('detect', 'build'):
        (bp / 'bin' / name).symlink_to('run')
    for name in ('app', 'layers', 'platform/env', 'platform/bindings/upx'):
        (smoke / name).mkdir(parents=True, exist_ok=True)
    binding = smoke / 'platform/bindings/upx'
    (binding / 'type').write_text('dependency-mapping')
    (binding / dependency['sha256']).write_text('file:///out/upx.tar.xz')
    (smoke / 'plan.toml').write_text('[[entries]]\nname="upx"\n')
    script = '''set -eu
export CNB_BUILDPACK_DIR=/out/smoke/bp CNB_LAYERS_DIR=/out/smoke/layers
export CNB_PLATFORM_DIR=/out/smoke/platform CNB_BP_PLAN_PATH=/out/smoke/plan.toml
export CNB_BUILD_PLAN_PATH=/out/smoke/detect.toml CNB_STACK_ID=io.buildpacks.stacks.jammy
export CNB_TARGET_OS=linux CNB_TARGET_ARCH=amd64
/out/smoke/bp/bin/detect
grep -q 'name = "upx"' /out/smoke/detect.toml
/out/smoke/bp/bin/build
test -L /out/smoke/layers/upx/bin/upx
test "$('/out/smoke/layers/upx/bin/upx' --version | head -n 1)" = 'upx 5.2.0'
cp /out/probe /out/smoke/app/probe
before=$(sha256sum /out/smoke/app/probe | cut -d ' ' -f 1)
/out/smoke/layers/upx/bin/upx -1 /out/smoke/app/probe
test "$(sha256sum /out/smoke/app/probe | cut -d ' ' -f 1)" != "$before"
/out/smoke/layers/upx/bin/upx -t /out/smoke/app/probe
test "$(/out/smoke/app/probe)" = cnb-upx-security-smoke
/out/smoke/layers/upx/bin/upx -d /out/smoke/app/probe
test "$(sha256sum /out/smoke/app/probe | cut -d ' ' -f 1)" = "$before"
test "$(/out/smoke/app/probe)" = cnb-upx-security-smoke
'''
    log = checked(['docker', 'run', '--rm', '--network=none', '--user', str(os.getuid()) + ':' + str(os.getgid()),
                   '--cap-drop=ALL', '--security-opt=no-new-privileges', '--read-only', '--tmpfs', '/tmp:rw,exec,nosuid',
                   '-v', str(output) + ':/out', '-w', '/out/smoke/app', compiler, '/bin/sh', '-ec', script],
                  environment=environment, timeout=300)
    (output / 'upx-smoke.log').write_text(log + '\n')
    return {'dependency_sha256': dependency['sha256'], 'network': 'none', 'detect_build': True,
            'compress_test_execute_decompress_roundtrip': True, 'log_sha256': file_sha(output / 'upx-smoke.log')}


def _path(name):
    value = PurePosixPath(name.removeprefix('./').lstrip('/'))
    if '..' in value.parts:
        raise ValueError('unsafe buildpack layer path')
    return str(value)


def replace_layer(original, targets, binaries, destination):
    """Replace executable bytes inside the original BP layer, preserving all headers/links."""
    expected = {_path(item['image_path']): item for item in targets}
    if len(expected) != len(targets) or set(binaries) != set(expected):
        raise ValueError('replacement binaries must exactly cover the selected audited layer targets')
    found = set()
    raw = io.BytesIO()
    with tarfile.open(original, mode='r:*') as source, tarfile.open(fileobj=raw, mode='w', format=tarfile.PAX_FORMAT) as output:
        for entry in source:
            name = _path(entry.name)
            header = copy.copy(entry)
            if name in expected:
                if name in found or not entry.isreg():
                    raise ValueError('audited executable must be one unique regular layer file')
                old = source.extractfile(entry).read()
                if hashlib.sha256(old).hexdigest() != expected[name]['sha256']:
                    raise ValueError('original buildpack executable differs from the audited SHA256')
                data = Path(binaries[name]).read_bytes()
                header.size = len(data)
                header.pax_headers = dict(header.pax_headers)
                header.pax_headers.pop('size', None)
                output.addfile(header, io.BytesIO(data))
                found.add(name)
            else:
                output.addfile(header, source.extractfile(entry) if entry.isreg() else None)
    if found != set(expected):
        raise ValueError('original buildpack layer is missing an audited executable')
    uncompressed = raw.getvalue()
    with Path(destination).open('wb') as stream:
        with gzip.GzipFile(fileobj=stream, mode='wb', filename='', mtime=0) as compressed:
            compressed.write(uncompressed)
    return {'diff_id': digest(uncompressed), 'digest': 'sha256:' + file_sha(destination),
            'size': Path(destination).stat().st_size}


def _blob(layout, descriptor):
    checksum = descriptor['digest']
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', checksum):
        raise ValueError('OCI descriptor requires SHA256')
    path = layout / 'blobs/sha256' / checksum.split(':')[1]
    if file_sha(path) != checksum.split(':')[1] or path.stat().st_size != descriptor['size']:
        raise ValueError('OCI blob differs from its immutable descriptor')
    return path


def _write_blob(layout, value):
    data = canonical(value)
    checksum = digest(data)
    (layout / 'blobs/sha256' / checksum.split(':')[1]).write_bytes(data)
    return checksum, len(data)


def replace_layout_layers(layout, changes, provenance):
    """Update the real OCI layer descriptors, config DiffIDs and Pack layer locator together."""
    layout = Path(layout)
    index = json.loads((layout / 'index.json').read_text())
    if len(index.get('manifests', [])) != 1:
        raise ValueError('PHP repair requires a single audited amd64 image manifest')
    descriptor = index['manifests'][0]
    manifest = json.loads(_blob(layout, descriptor).read_text())
    config = json.loads(_blob(layout, manifest['config']).read_text())
    if config.get('os') != 'linux' or config.get('architecture') != 'amd64':
        raise ValueError('PHP repair is limited to the actual amd64 Builder')
    original_config = copy.deepcopy(config)
    diff_ids = config['rootfs']['diff_ids']
    if len(diff_ids) != len(manifest['layers']) or any(diff_ids.count(old) != 1 for old in changes):
        raise ValueError('buildpack layer DiffID is missing or ambiguous in the original image')
    labels = config['config']['Labels']
    packs = json.loads(labels[LAYERS_LABEL])
    for old, replacement in changes.items():
        position = diff_ids.index(old)
        blob = Path(replacement['path'])
        if file_sha(blob) != replacement['digest'].split(':')[1]:
            raise ValueError('rebuilt layer compressed digest changed')
        with gzip.open(blob, 'rb') as stream:
            if 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest() != replacement['diff_id']:
                raise ValueError('rebuilt layer actual DiffID differs from its Pack locator')
        if manifest['layers'][position]['mediaType'] not in (
                'application/vnd.oci.image.layer.v1.tar+gzip', 'application/vnd.docker.image.rootfs.diff.tar.gzip'):
            raise ValueError('audited buildpack layer must use its original gzip media type')
        target = layout / 'blobs/sha256' / replacement['digest'].split(':')[1]
        target.write_bytes(blob.read_bytes())
        manifest['layers'][position] = {**manifest['layers'][position], 'digest': replacement['digest'],
                                        'size': replacement['size']}
        diff_ids[position] = replacement['diff_id']
        matched = False
        for versions in packs.values():
            for metadata in versions.values():
                if metadata.get('layerDiffID') == old:
                    metadata['layerDiffID'] = replacement['diff_id']
                    matched = True
        if not matched:
            raise ValueError('rebuilt layer has no original Pack buildpack layer locator')
    labels[LAYERS_LABEL] = json.dumps(packs, separators=(',', ':'))
    labels['io.rainbond.php-remediation'] = canonical(provenance).decode()
    config.setdefault('history', []).append({'empty_layer': True, 'created_by': 'Rainbond audited PHP buildpack layer security repair'})
    # No ID, version, API, target, order, stack or unrelated image setting is rewritten.
    for key in original_config['config']['Labels']:
        if key != LAYERS_LABEL and labels[key] != original_config['config']['Labels'][key]:
            raise ValueError('unrelated Builder label changed')
    checksum, size = _write_blob(layout, config)
    manifest['config'] = {**manifest['config'], 'digest': checksum, 'size': size}
    checksum, size = _write_blob(layout, manifest)
    index['manifests'][0] = {**descriptor, 'digest': checksum, 'size': size}
    (layout / 'index.json').write_bytes(canonical(index))
    return checksum


VERIFY_MODULE = '''package main
import("encoding/json";"os")
func main(){b,e:=os.ReadFile(os.Args[1]);if e!=nil{panic(e)};var m map[string]any;if e=json.Unmarshal(b,&m);e!=nil{panic(e)}
for i,k:=range []string{"Path","Version","Sum","GoModSum"}{if m[k]!=os.Args[i+2]{panic("module checksum mismatch")}};if m["Error"]!=nil{panic("module download error")}}
'''


def source_modules(source_targets, recipe):
    repairs = {repair for item in source_targets for repair in item['repairs']}
    return [recipe['modules'][name] for repair, name in (
        ('ar-negative-size-guard', 'ar'), ('x/net@v0.62.0', 'httpd_net'),
        ('brotli@v1.2.7', 'httpd_brotli'), ('compress@v1.20.2', 'httpd_compress')) if repair in repairs]


def compile_source(source_targets, recipe, compiler, source, output, cache, environment):
    first = source_targets[0]
    checked(['git', 'init', source], environment=environment)
    checked(['git', '-C', source, 'remote', 'add', 'origin', first['source_url']], environment=environment)
    checked(['git', '-C', source, '-c', 'core.hooksPath=/dev/null', 'fetch', '--depth=1', 'origin', first['source_commit']], environment=environment)
    checked(['git', '-C', source, '-c', 'core.hooksPath=/dev/null', 'checkout', '--detach', 'FETCH_HEAD'], environment=environment)
    if (checked(['git', '-C', source, 'rev-parse', 'HEAD'], environment=environment) != first['source_commit']
            or file_sha(source / 'go.mod') != first['source_go_mod_sha256']):
        raise ValueError('PHP source checkout or original go.mod differs from the audited commit')
    for item in source_targets:
        if item.get('build_target_primary_script_sha256') and file_sha(source / 'scripts/build.sh') != item['build_target_primary_script_sha256']:
            raise ValueError('paired npm helper build script differs from the audited source')
    derivative = first.get('source_rebuild')
    if derivative:
        verify_upx_source(first, source)
    original_tree = checked(['git', '-C', source, 'rev-parse', 'HEAD^{tree}'], environment=environment)
    modules = source_modules(source_targets, recipe)
    output.mkdir()
    (output / 'verify.go').write_text(VERIFY_MODULE)
    if derivative:
        (output / 'probe.go').write_text('package main\nimport "fmt"\nfunc main(){fmt.Println("cnb-upx-security-smoke")}\n')
    script = ['set -eu', 'test "$(go env GOVERSION)" = go1.27.4',
              'export CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOAMD64=v1 GOTOOLCHAIN=local GOWORK=off',
              'export GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1',
              'unset GOPRIVATE GONOSUMDB GONOPROXY GOFLAGS', 'test -z "$(git status --porcelain)"']
    for number, module in enumerate(modules):
        spec = module['path'] + '@' + module['version']
        record = '/out/module-' + str(number) + '.json'
        script += ['go mod download -json ' + shlex.quote(spec) + ' > ' + record,
                   'go run /out/verify.go ' + record + ' ' + ' '.join(shlex.quote(module[key]) for key in ('path', 'version', 'sum', 'go_mod_sum'))]
        operation = '-replace=' + module['replace'] + '=' + spec if 'replace' in module else '-require=' + spec
        script.append('go mod edit ' + shlex.quote(operation))
    script += (['go mod download'] if derivative else ['go mod tidy'])
    script += ['go mod verify', 'go list -m -json all > /out/modules.json',
               'git diff --binary -- go.mod go.sum > /out/source.patch', 'cp go.mod /out/go.mod', 'cp go.sum /out/go.sum',
               'export GOFLAGS=-mod=readonly', 'go test ./... -run Unit -count=1 > /out/unit.log',
               'go run golang.org/x/vuln/cmd/govulncheck@v1.10.0 ./... > /out/govuln.log']
    for item in source_targets:
        name = PurePosixPath(item['image_path']).name
        script += ['go build -mod=readonly -buildvcs=true -ldflags "-s -w" -o /out/' + name + ' ' + shlex.quote(item['build_target']),
                   'go version -m /out/' + name + ' > /out/' + name + '-buildinfo.txt']
    if derivative:
        script += ['go list -mod=readonly -f "{{.DefaultGODEBUG}}" ./run > /out/default-godebug.txt',
                   'go build -mod=readonly -ldflags "-s -w" -o /out/probe /out/probe.go']
    try:
        checked(['docker', 'run', '--rm', '--user', str(os.getuid()) + ':' + str(os.getgid()), '--cap-drop=ALL',
                 '--security-opt=no-new-privileges', '--read-only', '--tmpfs', '/tmp:rw,exec,nosuid',
                 '-v', str(source) + ':/workspace', '-v', str(output) + ':/out', '-v', str(cache) + ':/go',
                 '-e', 'GOPATH=/go', '-e', 'GOCACHE=/go/cache', '-w', '/workspace', compiler,
                 '/bin/sh', '-ec', '\n'.join(script)], environment=environment, timeout=3600)
    except RuntimeError as error:
        logs = '\n'.join((output / name).read_text()[-8000:] for name in ('unit.log', 'govuln.log') if (output / name).exists())
        raise RuntimeError(str(error) + '\nPublic source Unit/govuln output: ' + logs) from error
    changed = set(checked(['git', '-C', source, 'diff', '--name-only'], environment=environment).splitlines())
    untracked = checked(['git', '-C', source, 'ls-files', '--others', '--exclude-standard'], environment=environment)
    if changed - {'go.mod', 'go.sum'} or untracked:
        raise ValueError('source tests changed unaudited PHP source files')
    if any(file_sha(source / name) != file_sha(output / name) for name in ('go.mod', 'go.sum')):
        raise ValueError('source module graph changed after its recorded repair evidence')
    if derivative:
        verify_upx_source(first, source)
        if changed:
            raise ValueError('UPX derivative must use its clean official source and module graph without undisclosed patches')
    rebuilt = {}
    for item in source_targets:
        name = PurePosixPath(item['image_path']).name
        file = output / name
        data = file.read_bytes()
        if data[:6] != b'\x7fELF\x02\x01' or int.from_bytes(data[18:20], 'little') != 62:
            raise ValueError('rebuilt PHP executable is not a native amd64 ELF')
        info = (output / (name + '-buildinfo.txt')).read_text()
        if ('go1.27.4' not in info.splitlines()[0] or '\tpath\t' + item['main_package'] not in info
                or '\tbuild\tCGO_ENABLED=0' not in info or '\tbuild\tGOARCH=amd64' not in info):
            raise ValueError('rebuilt PHP executable has unexpected compiler, package or native settings')
        expected_modified = 'true' if changed else 'false'
        if item['main_package'] != 'command-line-arguments' and ('vcs.revision=' + item['source_commit'] not in info or 'vcs.modified=' + expected_modified not in info):
            raise ValueError('rebuilt PHP executable must disclose its actual patched VCS revision')
        if derivative:
            verify_upx_buildinfo(item, info, (output / 'default-godebug.txt').read_text().strip())
        for module in modules:
            if '\t' + module['path'] + '\t' + module['version'] not in info or module['sum'] not in info:
                raise ValueError('rebuilt PHP executable does not link the exact audited security module')
        rebuilt[_path(item['image_path'])] = str(file)
    evidence = {'source_url': first['source_url'], 'source_commit': first['source_commit'], 'source_tree': original_tree,
                     'patch_sha256': file_sha(output / 'source.patch'), 'modules_sha256': file_sha(output / 'modules.json'),
                     'go_mod_sha256': file_sha(output / 'go.mod'), 'go_sum_sha256': file_sha(output / 'go.sum'),
                'candidate_vcs_modified': bool(changed), 'binaries': {key: file_sha(value) for key, value in rebuilt.items()}}
    if derivative:
        evidence['source_rebuild'] = copy.deepcopy(derivative)
        evidence['compiler_default_godebug'] = (output / 'default-godebug.txt').read_text().strip()
        evidence['upx_behavior'] = upx_smoke(first, source, output, compiler, environment)
    return rebuilt, evidence


def build(compiler, work_dir, target, buildpacks=None):
    recipe = load_recipe()
    selected = select_targets(recipe, buildpacks)
    if platform.system() != 'Linux' or platform.machine() != 'x86_64':
        raise ValueError('PHP repair requires a native Linux amd64 runner')
    if not isinstance(compiler, str) or not COMPILER.fullmatch(compiler):
        raise ValueError('PHP repair requires the digest-pinned official Go 1.27.4 compiler')
    if not isinstance(target, str) or not TARGET.fullmatch(target) or '..' in target:
        raise ValueError('PHP repair requires an explicit registry/repository:tag candidate')
    work = Path(work_dir).resolve()
    if work.exists() and any(work.iterdir()):
        raise ValueError('PHP repair work directory must be empty')
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    auth = work / 'auth'; auth.mkdir(); (auth / 'config.json').write_text('{"auths":{}}\n')
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(DOCKER_CONFIG=str(auth), GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
    try:
        checked(['crane', 'digest', target], environment=environment)
    except RuntimeError as error:
        if not any(marker in str(error) for marker in ('MANIFEST_UNKNOWN', 'NAME_UNKNOWN', '404')):
            raise
    else:
        raise ValueError('candidate tag exists; refusing to overwrite it')
    layout = work / 'oci'
    checked(['crane', 'pull', '--platform', 'linux/amd64', '--format=oci', BASE_IMAGE, layout], environment=environment)
    index = json.loads((layout / 'index.json').read_text())
    if len(index.get('manifests', [])) != 1 or index['manifests'][0]['digest'] != BASE_IMAGE.split('@')[1]:
        raise ValueError('pulled PHP OCI manifest differs from the exact audited image digest')
    manifest = json.loads(_blob(layout, index['manifests'][0]).read_text())
    config = json.loads(_blob(layout, manifest['config']).read_text())
    if config.get('architecture') != 'amd64' or config.get('os') != 'linux':
        raise ValueError('audited PHP base is not the expected amd64 image')
    cache = work / 'go-cache'; cache.mkdir()
    groups = {}
    for item in selected:
        groups.setdefault((item['source_url'], item['source_commit']), []).append(item)
    binaries, sources = {}, []
    for number, group in enumerate(groups.values()):
        rebuilt, evidence = compile_source(group, recipe, compiler, work / ('source-' + str(number)), work / ('out-' + str(number)), cache, environment)
        binaries.update(rebuilt); sources.append(evidence)
    changes = {}
    for old in {item['original_layer_diff_id'] for item in selected}:
        group = [item for item in selected if item['original_layer_diff_id'] == old]
        position = config['rootfs']['diff_ids'].index(old)
        original = _blob(layout, manifest['layers'][position])
        packs = json.loads(config['config']['Labels'][LAYERS_LABEL])
        for item in group:
            metadata = packs[item['buildpack_id']][item['buildpack_version']]
            if metadata.get('layerDiffID') != old or metadata.get('api') != item['api'] or metadata.get('targets') != item['targets']:
                raise ValueError('original Pack buildpack identity/API/targets/layer differs from the audited lock')
        output = work / ('layer-' + str(position) + '.tar.gz')
        replacement = replace_layer(original, group, {name: binaries[name] for name in [_path(item['image_path']) for item in group]}, output)
        changes[old] = {**replacement, 'path': str(output)}
    provenance = {'recipe_version': RECIPE_VERSION, 'recipe_sha256': file_sha(HERE / 'php-remediation.json'),
                  'recipe_canonical_sha256': RECIPE_CANONICAL_SHA256, 'base_image': BASE_IMAGE,
                  'compiler_image': compiler, 'architecture': 'amd64', 'complete': len(selected) == len(recipe['targets']),
                  'selected_targets': [item['image_path'] for item in selected], 'sources': sources}
    expected_digest = replace_layout_layers(layout, changes, provenance)
    checked(['crane', 'push', layout, target], environment=environment)
    actual = checked(['crane', 'digest', target], environment=environment)
    if actual != expected_digest:
        raise ValueError('pushed repaired PHP manifest differs from the verified OCI layout')
    provenance['image'] = target.split('@')[0] + '@' + actual
    provenance['layers'] = changes
    (work / 'provenance.json').write_bytes(canonical(provenance))
    return provenance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['build'])
    for name in ('compiler-image', 'work-dir', 'target', 'output'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--buildpack', action='append', help='diagnostic partial repair of an exact audited BP ID')
    args = parser.parse_args()
    result = build(args.compiler_image, args.work_dir, args.target, args.buildpack)
    Path(args.output).write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
