#!/usr/bin/env python3
"""Repair only the explicitly audited native Noble buildpack image layers."""
import argparse
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path,PurePosixPath
import platform
import re
import shlex
import subprocess
import urllib.request

import php_repair
import cpython_runtime
import runtime_vendor

HERE=Path(__file__).resolve().parent
RECIPE_VERSION='noble-buildpacks-rainbond.2-python-runtime'
RECIPE_CANONICAL_SHA256='f414cecda25c0f1d81a539186bb717f5cd5bb78b5115b505e2fca73ca1d27141'
LAYERS_LABEL=php_repair.LAYERS_LABEL
canonical=php_repair.canonical
file_sha=php_repair.file_sha
checked=php_repair.checked
_path=php_repair._path
_blob=php_repair._blob
_write_blob=php_repair._write_blob
VERIFY_MODULE=php_repair.VERIFY_MODULE
COMPILER=re.compile(r'docker\.io/library/golang:1\.27\.5@sha256:[a-f0-9]{64}')
X_NET_CLOSURE={
    'golang.org/x/net':('v0.64.0','h1:53ifrhEzp+ONK30skBCpjs0ucZyn/eIpWUhqQQjrFNM='),
    'golang.org/x/crypto':('v0.60.0','h1:ZZMKc4TJTB73XU6H3cfAlI5bOWTnn47DUwAop52Vv/I='),
    'golang.org/x/sync':('v0.25.0','h1:dJnifr0nMV8/SBnBvdo4eSGGnrc3O4FFx6IqvtLcmRs='),
    'golang.org/x/sys':('v0.50.0','h1:dkKZEFTEKaLr1sjhs0WiKqoi8Jj5nHbS3Njmx1UoMJs='),
    'golang.org/x/term':('v0.48.0','h1:G6UU1eiSB8nl3DzeUGt7Mg+2SctI8tPS6Z5/mBt6cOk='),
    'golang.org/x/text':('v0.44.0','h1:YItdp/mQNGnsmrgpcdA5yQ3bnRxCfo/Tj/iByGW9GGo='),
}


def load_recipe():
    recipe=json.loads((HERE/'noble-remediation.json').read_text())
    if (hashlib.sha256(canonical(recipe)).hexdigest()!=RECIPE_CANONICAL_SHA256 or recipe.get('complete') is not True
            or recipe.get('recipe_version')!=RECIPE_VERSION or set(recipe.get('architectures',[]))!={'amd64','arm64'}):
        raise ValueError('Noble recipe must contain the complete explicitly audited native target set')
    return recipe


def native(architecture):
    host={'x86_64':'amd64','aarch64':'arm64','arm64':'arm64'}.get(platform.machine())
    if platform.system()!='Linux' or architecture not in ('amd64','arm64') or host!=architecture:
        raise ValueError('Noble repair requires the matching native Linux runner')


def source_modules(targets,recipe):
    if not any('ar-negative-size-guard' in item['repairs'] for item in targets):
        return []
    result=[recipe['modules']['ar']]
    if 'x_net' in recipe.get('modules',{}):
        result.append(recipe['modules']['x_net'])
    return result


def verify_upx_source(item,source):
    php_repair.verify_upx_source(item,source)


def verify_upx_buildinfo(item,info,generated_default_godebug):
    audit=item['source_rebuild']
    dependencies=[line for line in info.splitlines() if line.startswith('\tdep\t')]
    settings=[line for line in info.splitlines() if line.startswith('\tbuild\t')]
    expected=audit['candidate_build_settings']+['\tbuild\tvcs.modified=false','\tbuild\tDefaultGODEBUG='+audit['candidate_default_godebug']]
    if generated_default_godebug!=audit['candidate_default_godebug'] or dependencies!=audit['linked_module_records'] or sorted(settings)!=sorted(expected):
        raise ValueError('native UPX derivative modules/settings differ from its explicitly audited source contract')


def upx_smoke(item, source, output, compiler, environment, architecture):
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
export CNB_BUILD_PLAN_PATH=/out/smoke/detect.toml CNB_STACK_ID=io.buildpacks.stacks.noble
export CNB_TARGET_OS=linux CNB_TARGET_ARCH=__NATIVE_ARCH__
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
    script = script.replace('__NATIVE_ARCH__', architecture)
    log = checked(['docker', 'run', '--rm', '--platform', 'linux/' + architecture, '--network=none', '--user', str(os.getuid()) + ':' + str(os.getgid()),
                   '--cap-drop=ALL', '--security-opt=no-new-privileges', '--read-only', '--tmpfs', '/tmp:rw,exec,nosuid',
                   '-v', str(output) + ':/out', '-w', '/out/smoke/app', compiler, '/bin/sh', '-ec', script],
                  environment=environment, timeout=300)
    (output / 'upx-smoke.log').write_text(log + '\n')
    return {'dependency_sha256': dependency['sha256'], 'network': 'none', 'detect_build': True,
            'compress_test_execute_decompress_roundtrip': True, 'log_sha256': file_sha(output / 'upx-smoke.log')}


def validate_test_patch_inputs(source,patches):
    paths=[]
    for patch in patches:
        if (patch.get('path')!='dotnet_publish_process_test.go' or patch['path'] in paths
                or hashlib.sha256(patch['diff'].encode()).hexdigest()!=patch['diff_sha256']
                or file_sha(source/patch['path'])!=patch['before_sha256']):
            raise ValueError('native test fixture differs from the explicitly reviewed path/before bytes/diff')
        paths.append(patch['path'])
    return paths


def verify_source_changes(changed,untracked,source,patches):
    allowed={'go.mod','go.sum',*(patch['path'] for patch in patches)}
    if changed-allowed or untracked:
        raise ValueError('source tests changed unaudited Noble implementation or test files')
    for patch in patches:
        if file_sha(source/patch['path'])!=patch['after_sha256']:
            raise ValueError('native test fixture bytes changed outside the exact reviewed patch')
    return True


def compile_source(source_targets, recipe, compiler, source, output, cache, environment, architecture):
    first = source_targets[0]
    runtime_contract = cpython_runtime.contract(source_targets, recipe)
    node_contract = runtime_vendor.node_contract(source_targets)
    checked(['git', 'init', source], environment=environment)
    checked(['git', '-C', source, 'remote', 'add', 'origin', first['source_url']], environment=environment)
    fetch_ref = ('refs/tags/' + runtime_contract['source_tag'] + ':refs/tags/' + runtime_contract['source_tag']) if runtime_contract else first['source_commit']
    checked(['git', '-C', source, '-c', 'core.hooksPath=/dev/null', 'fetch', '--depth=1', 'origin', fetch_ref], environment=environment)
    checked(['git', '-C', source, '-c', 'core.hooksPath=/dev/null', 'checkout', '--detach', 'FETCH_HEAD'], environment=environment)
    if runtime_contract and checked(['git', '-C', source, 'rev-parse', runtime_contract['source_tag']+'^{commit}'], environment=environment) != first['source_commit']:
        raise ValueError('official CPython source tag does not peel to its exact reviewed commit')
    if (checked(['git', '-C', source, 'rev-parse', 'HEAD'], environment=environment) != first['source_commit']
            or file_sha(source / 'go.mod') != first['source_go_mod_sha256']):
        raise ValueError('Noble source checkout or original go.mod differs from the audited commit')
    if checked(['git', '-C', source, 'status', '--porcelain'], environment=environment):
        raise ValueError('Noble source must be clean before any explicit repair is applied')
    for item in source_targets:
        if item.get('build_target_primary_script_sha256') and file_sha(source / 'scripts/build.sh') != item['build_target_primary_script_sha256']:
            raise ValueError('paired npm helper build script differs from the audited source')
    derivative = first.get('source_rebuild')
    if derivative:
        verify_upx_source(first, source)
    original_tree = checked(['git', '-C', source, 'rev-parse', 'HEAD^{tree}'], environment=environment)
    modules = source_modules(source_targets, recipe)
    test_patches = [patch for patch in recipe.get('test_patches',[])
                    if patch['source_url']==first['source_url'] and patch['source_commit']==first['source_commit']]
    test_paths = validate_test_patch_inputs(source,test_patches)
    output.mkdir()
    if runtime_contract:
        cpython_runtime.stage(source_targets, recipe, source, output, HERE/'cpython-runtime', checked, environment)
    if node_contract:
        if first.get('runtime_source') is not None:
            node_contract=runtime_vendor.stage_node_current(source_targets,source,output,architecture)
        else:runtime_vendor.stage_node(source_targets,source,output)
    for number,patch in enumerate(test_patches):
        (output/('test-fixture-'+str(number)+'.patch')).write_text(patch['diff'])
    (output / 'verify.go').write_text(VERIFY_MODULE)
    if derivative:
        (output / 'probe.go').write_text('package main\nimport "fmt"\nfunc main(){fmt.Println("cnb-upx-security-smoke")}\n')
    script = ['set -eu', 'test "$(go env GOVERSION)" = go1.27.5', 'test "$(go env GOHOSTOS)" = linux',
              'test "$(go env GOHOSTARCH)" = ' + architecture,
              'export CGO_ENABLED=0 GOOS=linux GOARCH=' + architecture + ' GOTOOLCHAIN=local GOWORK=off',
              'export GOAMD64=v1' if architecture == 'amd64' else 'export GOARM64=v8.0',
              'export GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1',
              'unset GOPRIVATE GONOSUMDB GONOPROXY GOFLAGS']
    if not runtime_contract and not node_contract:
        script += ['test -z "$(git status --porcelain)"']
    if any('replace' not in module for module in modules):
        script += ['cp go.sum /out/pre-xnet.go.sum', 'go list -m -json all > /out/modules-pre-xnet.json']
    for number,patch in enumerate(test_patches):
        patchfile='/out/test-fixture-'+str(number)+'.patch'
        script += ['git apply --check '+patchfile,'git apply '+patchfile]
    for number, module in enumerate(modules):
        spec = module['path'] + '@' + module['version']
        record = '/out/module-' + str(number) + '.json'
        script += ['go mod download -json ' + shlex.quote(spec) + ' > ' + record,
                   'go run /out/verify.go ' + record + ' ' + ' '.join(shlex.quote(module[key]) for key in ('path', 'version', 'sum', 'go_mod_sum'))]
        operation = '-replace=' + module['replace'] + '=' + spec if 'replace' in module else '-require=' + spec
        script.append('go mod edit ' + shlex.quote(operation))
    script += (['go mod download'] if derivative else ['go mod tidy'])
    script += ['go mod verify', 'go list -m -json all > /out/modules.json',
               'git diff --binary -- go.mod go.sum ' + ' '.join(shlex.quote(path) for path in sorted(set(test_paths) | (cpython_runtime.HOOKS if runtime_contract else set()) | (set(node_contract['before']) - {'go.mod', 'go.sum'} if node_contract else set()))) + ' > /out/source.patch', 'cp go.mod /out/go.mod', 'cp go.sum /out/go.sum',
               'export GOFLAGS=-mod=readonly']
    if node_contract:
        script += ['go test -p 2 . ./run/... ./fakes/... -count=1 > /out/unit.log',
                   'go build -p 2 ./... > /out/build.log', 'go vet -p 2 ./... > /out/vet.log',
                   'go run golang.org/x/vuln/cmd/govulncheck@v1.10.0 -json ./... > /out/govuln.json']
    elif runtime_contract:
        script += ["go test -p 2 ./... -run 'Unit|Runtime' -count=1 > /out/unit.log",
                   'go build -p 2 ./... > /out/build.log', 'go vet -p 2 ./... > /out/vet.log',
                   'go run golang.org/x/vuln/cmd/govulncheck@v1.10.0 -json ./... > /out/govuln.json']
    else:
        script += ['go test ./... -run Unit -count=1 > /out/unit.log']
    script += ['go run golang.org/x/vuln/cmd/govulncheck@v1.10.0 ./... > /out/govuln.log']
    for item in source_targets:
        name = PurePosixPath(item['image_path']).name
        script += ['go build -mod=readonly -buildvcs=true -ldflags "-s -w" -o /out/' + name + ' ' + shlex.quote(item['build_target']),
                   'go version -m /out/' + name + ' > /out/' + name + '-buildinfo.txt',
                   'go list -mod=readonly -f "{{.DefaultGODEBUG}}" ' + shlex.quote(item['build_target']) + ' > /out/' + name + '-default-godebug.txt']
    if derivative:
        script += ['go list -mod=readonly -f "{{.DefaultGODEBUG}}" ./run > /out/default-godebug.txt',
                   'go build -mod=readonly -ldflags "-s -w" -o /out/probe /out/probe.go']
    try:
        checked(['docker', 'run', '--rm', '--platform', 'linux/' + architecture, '--user', str(os.getuid()) + ':' + str(os.getgid()), '--cap-drop=ALL',
                 '--security-opt=no-new-privileges', '--read-only', '--tmpfs', '/tmp:rw,exec,nosuid',
                 '-v', str(source) + ':/workspace', '-v', str(output) + ':/out', '-v', str(cache) + ':/go',
                 '-e', 'GOPATH=/go', '-e', 'GOCACHE=/go/cache', '-w', '/workspace', compiler,
                 '/bin/sh', '-ec', '\n'.join(script)], environment=environment, timeout=3600)
    except RuntimeError as error:
        logs = '\n'.join((output / name).read_text()[-8000:] for name in ('unit.log', 'govuln.log') if (output / name).exists())
        raise RuntimeError(str(error) + '\nPublic source Unit/govuln output: ' + logs) from error
    changed = set(checked(['git', '-C', source, 'diff', '--name-only'], environment=environment).splitlines())
    untracked = checked(['git', '-C', source, 'ls-files', '--others', '--exclude-standard'], environment=environment)
    if runtime_contract:
        cpython_runtime.validate_changes(source_targets, recipe, source, changed, set(untracked.splitlines()))
        cpython_runtime.verify_module_files(runtime_contract, output)
    elif node_contract:
        runtime_vendor.verify_node_source(node_contract, source, changed, set(untracked.splitlines()))
    else:
        verify_source_changes(changed,untracked,source,test_patches)
    for number,patch in enumerate(test_patches):
        if file_sha(output/('test-fixture-'+str(number)+'.patch'))!=patch['diff_sha256']:
            raise ValueError('reviewed test fixture patch evidence changed after source execution')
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
        if data[:6] != b'\x7fELF\x02\x01' or int.from_bytes(data[18:20], 'little') != {'amd64':62,'arm64':183}[architecture]:
            raise ValueError('rebuilt Noble executable is not a matching native ELF')
        info = (output / (name + '-buildinfo.txt')).read_text()
        if ('go1.27.5' not in info.splitlines()[0] or '\tpath\t' + item['main_package'] not in info
                or '\tbuild\tCGO_ENABLED=0' not in info or '\tbuild\tGOARCH=' + architecture not in info):
            raise ValueError('rebuilt Noble executable has unexpected compiler, package or native settings')
        expected_modified = 'true' if changed else 'false'
        if item['main_package'] != 'command-line-arguments' and ('vcs.revision=' + item['source_commit'] not in info or 'vcs.modified=' + expected_modified not in info):
            raise ValueError('rebuilt Noble executable must disclose its actual patched VCS revision')
        verify_target_contract(item, info, (output / (name + '-default-godebug.txt')).read_text().strip(), recipe, output/'modules.json')
        if derivative:
            verify_upx_buildinfo(item, info, (output / 'default-godebug.txt').read_text().strip())
        for module in modules:
            if 'replace' in module:
                if '\t' + module['path'] + '\t' + module['version'] not in info or module['sum'] not in info:
                    raise ValueError('rebuilt Noble executable does not link the exact audited security module')
            elif '\tdep\t' + module['path'] + '\t' in info:
                if '\tdep\t' + module['path'] + '\t' + module['version'] + '\t' + module['sum'] not in info:
                    raise ValueError('rebuilt Noble executable does not link the exact audited security module')
        rebuilt[_path(item['image_path'])] = str(file)
    rebuilt.update(runtime_vendor.node_package_files(source_targets, output))
    evidence = {'source_url': first['source_url'], 'source_commit': first['source_commit'], 'source_tree': original_tree,
                     'patch_sha256': file_sha(output / 'source.patch'), 'modules_sha256': file_sha(output / 'modules.json'),
                     'go_mod_sha256': file_sha(output / 'go.mod'), 'go_sum_sha256': file_sha(output / 'go.sum'),
                'candidate_vcs_modified': bool(changed),
                'test_fixture_patches':[{key:value for key,value in patch.items() if key!='diff'} for patch in test_patches], 'binaries': {key: file_sha(value) for key, value in rebuilt.items()}}
    if runtime_contract:
        evidence['runtime_pip_repair'] = {'source_contract': copy.deepcopy(runtime_contract),
            'helper_files_sha256': copy.deepcopy(recipe['runtime_pip_repair']['helper_files_sha256']),
            'pip_wheel_sha256': recipe['runtime_pip_repair']['pip_wheel_sha256'],
            'checks': {name:True for name in ('original_unit', 'runtime_cache_tests', 'build', 'vet', 'govuln_json', 'govuln_text', 'selected_module_graph', 'native_elf')}}
    if node_contract:
        evidence['runtime_npm_repair'] = {'source_contract': copy.deepcopy(node_contract), 'assets_sha256': node_contract['generated']['outputs_sha256'] if node_contract.get('generated') else runtime_vendor.load_contract()['assets_sha256']}
        if node_contract.get('generated'):evidence['runtime_npm_repair']['generation']=copy.deepcopy(node_contract['generated'])
    if derivative:
        evidence['source_rebuild'] = copy.deepcopy(derivative)
        evidence['compiler_default_godebug'] = (output / 'default-godebug.txt').read_text().strip()
        evidence['upx_behavior'] = upx_smoke(first, source, output, compiler, environment, architecture)
    return rebuilt, evidence


def replace_layout_layers(layout, changes, provenance, architecture):
    """Update the real OCI layer descriptors, config DiffIDs and Pack layer locator together."""
    layout = Path(layout)
    index = json.loads((layout / 'index.json').read_text())
    if len(index.get('manifests', [])) != 1:
        raise ValueError('Noble repair requires a single audited native image manifest')
    descriptor = index['manifests'][0]
    manifest = json.loads(_blob(layout, descriptor).read_text())
    config = json.loads(_blob(layout, manifest['config']).read_text())
    if config.get('os') != 'linux' or config.get('architecture') != architecture:
        raise ValueError('Noble repair is limited to its actual native image')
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
    labels['io.rainbond.noble-remediation'] = canonical(provenance).decode()
    config.setdefault('history', []).append({'empty_layer': True, 'created_by': 'Rainbond audited Noble buildpack layer security repair'})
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


def verify_original_contract(item,info,default_godebug,pre_xnet_modules=None,pre_xnet_sum=None):
    deps=[];settings={}
    for line in info.splitlines()[1:]:
        fields=line.strip().split('\t')
        if len(fields)>=3 and fields[0]=='dep' and fields[1]!='github.com/blakesmith/ar':
            deps.append({'path':fields[1],'version':fields[2],'sum':fields[3] if len(fields)>3 else ''})
        if len(fields)==2 and fields[0]=='build' and '=' in fields[1]:
            key,value=fields[1].split('=',1);settings[key]=value
    if pre_xnet_modules is not None and Path(pre_xnet_modules).is_file():
        pre_graph=cpython_runtime.module_stream(Path(pre_xnet_modules).read_text())
        sums={}
        if pre_xnet_sum is not None and Path(pre_xnet_sum).is_file():
            for raw in Path(pre_xnet_sum).read_text().splitlines():
                parts=raw.split()
                if len(parts)>=3 and not parts[1].endswith('/go.mod'):
                    sums[(parts[0],parts[1])]=parts[2]
        for row in deps:
            if row['path'] in X_NET_CLOSURE and row['path'] in pre_graph:
                pre_ver=pre_graph[row['path']].get('Version','')
                pre_sum=pre_graph[row['path']].get('Sum') or sums.get((row['path'],pre_ver),'')
                if (row['version'],row['sum'])!=(pre_ver,pre_sum):
                    if (row['version'],row['sum'])!=X_NET_CLOSURE[row['path']]:
                        raise ValueError('candidate x/net security closure differs from audited repair: '+row['path'])
                    row['version']=pre_ver;row['sum']=pre_sum
    actual=hashlib.sha256(canonical(sorted(deps,key=lambda row:row['path']))).hexdigest()
    if actual!=item['expected_non_ar_modules_sha256']:
        raise ValueError('candidate linked modules changed outside the explicitly audited ar replacement: '+json.dumps({'buildpack_id':item.get('buildpack_id'),'version':item.get('buildpack_version'),'architecture':item.get('architecture'),'expected_hash':item['expected_non_ar_modules_sha256'],'actual_hash':actual},sort_keys=True))
    compared={key:value for key,value in settings.items() if key not in ('vcs.modified','DefaultGODEBUG')}
    if compared!=item['original_build_settings'] or settings.get('DefaultGODEBUG','')!=default_godebug:
        raise ValueError('candidate native build flags differ from the observed original or compiler-generated defaults')


def verify_target_contract(item, info, default_godebug, recipe, modules_file):
    if (not cpython_runtime.verify_target(item, info, default_godebug, recipe, modules_file)
            or item.get('preserve_non_ar_modules') is True):
        parent = Path(modules_file).parent
        verify_original_contract(item, info, default_godebug,
                                 pre_xnet_modules=parent / 'modules-pre-xnet.json',
                                 pre_xnet_sum=parent / 'pre-xnet.go.sum')


def build(lock,architecture,work_dir,registry):
    recipe=load_recipe();native(architecture)
    content=copy.deepcopy(lock);snapshot=content.pop('snapshot',None)
    if not isinstance(snapshot,str) or hashlib.sha256(json.dumps(content,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()[:16]!=snapshot:
        raise ValueError('Noble repair requires a complete valid immutable dependency lock')
    if not isinstance(registry,str) or not re.fullmatch(r'(?:127\.0\.0\.1|localhost):[0-9]{1,5}/[a-z0-9/_-]+',registry):
        raise ValueError('source rebuilds may push only to the caller-owned anonymous loopback registry')
    roles=[row for row in recipe['roles'] if row['architecture']==architecture]
    targets=[row for row in recipe['targets'] if row['architecture']==architecture]
    if len(roles)!=11 or len(targets)!=32:raise ValueError('both native Noble recipe scopes must remain complete')
    for role in roles:
        name=role['role'].removeprefix('buildpack-')
        if lock['buildpacks'].get(name,{}).get('image')!=role['image']:
            raise ValueError('Noble upstream role differs from its explicit audited image digest')
    compiler=recipe['compiler_image']
    if not COMPILER.fullmatch(compiler):raise ValueError('Noble source compiler must be the exact official Go1.27.5 image')
    work=Path(work_dir).resolve()
    if work.exists() and any(work.iterdir()):raise ValueError('Noble repair directory must be fresh and empty')
    work.mkdir(parents=True,exist_ok=True,mode=0o700)
    auth=work/'auth';auth.mkdir(mode=0o700);(auth/'config.json').write_text('{"auths":{}}\n')
    environment={key:value for key,value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(DOCKER_CONFIG=str(auth),GIT_CONFIG_GLOBAL='/dev/null',GIT_CONFIG_NOSYSTEM='1',GIT_TERMINAL_PROMPT='0')
    cache=work/'go-cache';cache.mkdir()
    groups={}
    for item in targets:
        groups.setdefault((item['source_url'],item['source_commit']),{})[item['image_path']]=item
    binaries={};sources=[]
    for number,unique in enumerate(groups.values()):
        members=list(unique.values())
        rebuilt,evidence=compile_source(members,recipe,compiler,work/('source-'+str(number)),work/('out-'+str(number)),cache,environment,architecture)
        for observed in targets:
            if (observed['source_url'], observed['source_commit']) == (members[0]['source_url'], members[0]['source_commit']):
                name = PurePosixPath(observed['image_path']).name
                verify_target_contract(observed, (work / ('out-'+str(number)) / (name+'-buildinfo.txt')).read_text(),
                                         (work / ('out-'+str(number)) / (name+'-default-godebug.txt')).read_text().strip(), recipe,
                                         work / ('out-'+str(number)) / 'modules.json')
        binaries.update(rebuilt);sources.append(evidence)
    outputs={}
    for number,role in enumerate(roles):
        name=role['role'].removeprefix('buildpack-');selected=[item for item in targets if item['role']==role['role']]
        layout=work/('oci-'+name)
        checked(['crane','pull','--platform','linux/'+architecture,'--format=oci',role['child'],layout],environment=environment)
        index=json.loads((layout/'index.json').read_text())
        if len(index.get('manifests',[]))!=1 or index['manifests'][0]['digest']!=role['child'].rsplit('@',1)[1]:
            raise ValueError('native upstream OCI manifest differs from the audited child')
        manifest=json.loads(_blob(layout,index['manifests'][0]).read_text());config=json.loads(_blob(layout,manifest['config']).read_text())
        if config.get('os')!='linux' or config.get('architecture')!=architecture:raise ValueError('Noble upstream config does not match its native target')
        changes={};packs=json.loads(config['config']['Labels'][LAYERS_LABEL])
        for diff in sorted({item['original_layer_diff_id'] for item in selected}):
            members=[item for item in selected if item['original_layer_diff_id']==diff];position=config['rootfs']['diff_ids'].index(diff)
            descriptor=manifest['layers'][position]
            if any(item['original_layer_descriptor']!=descriptor for item in members):raise ValueError('original layer bytes differ from the audited descriptor')
            original=_blob(layout,descriptor)
            for item in members:
                metadata=packs[item['buildpack_id']][item['buildpack_version']]
                if metadata.get('layerDiffID')!=diff or metadata.get('api')!=item['api'] or metadata.get('targets')!=item['targets']:
                    raise ValueError('original BP identity/API/targets/locator changed')
            output=work/('layer-'+name+'-'+str(position)+'.tar.gz')
            package_files={_path(item['image_path']):binaries[_path(item['image_path'])] for item in members}
            for item in members:
                prefix=_path(item['image_path']).rsplit('/bin/',1)[0]+'/'
                package_files.update({path:value for path,value in binaries.items() if path.startswith(prefix) and path not in package_files})
            patched=runtime_vendor.replace_layer(original,members,package_files,output)
            changes[diff]={**patched,'path':str(output)}
        provenance={'schema_version':1,'recipe_version':RECIPE_VERSION,'recipe_sha256':file_sha(HERE/'noble-remediation.json'),
                    'architecture':architecture,'snapshot':snapshot,'upstream_image':role['image'],'upstream_child':role['child'],
                    'compiler_image':compiler,'complete':True,'targets':[item['image_path'] for item in selected],
                    'original_dirty_artifacts':[{'path':item['image_path'],'sha256':item['sha256'],'assessment':item['original_dirty_assessment']} for item in selected if 'original_dirty_assessment' in item],
                    'source_records':sources}
        expected=replace_layout_layers(layout,changes,provenance,architecture)
        target=registry+'/'+name+':noble-security-'+snapshot+'-'+architecture
        try:checked(['crane','digest',target],environment=environment)
        except RuntimeError as error:
            if not any(token in str(error) for token in ('404','MANIFEST_UNKNOWN','NAME_UNKNOWN')):raise
        else:raise ValueError('loopback candidate target already exists')
        checked(['crane','push',layout,target],environment=environment)
        if checked(['crane','digest',target],environment=environment)!=expected:raise ValueError('rebuilt native candidate differs from its physical OCI manifest')
        record={**provenance,'image':target+'@'+expected,'layers':changes}
        (work/(name+'-result.json')).write_bytes(canonical(record));outputs[name]=record
    result={'schema_version':1,'snapshot':snapshot,'architecture':architecture,'recipe_version':RECIPE_VERSION,
            'recipe_sha256':file_sha(HERE/'noble-remediation.json'),'complete':True,'images':{name:row['image'] for name,row in outputs.items()},
            'roles':outputs,'final_composite_scan_and_native_apps_required':True}
    (work/'result.json').write_bytes(canonical(result));return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('lock','architecture','work-dir','registry','output'):parser.add_argument('--'+name,required=True)
    args=parser.parse_args();result=build(json.loads(Path(args.lock).read_text()),args.architecture,args.work_dir,args.registry)
    Path(args.output).write_bytes(canonical(result))


if __name__=='__main__':main()
