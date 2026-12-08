#!/usr/bin/env python3
"""Capture the original native Console build outputs and final benign receipts."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

from dev_build_proof import canonical, require, sha
import release_build_proof as producer

HERE = Path(__file__).resolve().parent
PROBES = HERE / 'console-security-probes'
ARGUMENTS = ('RELEASE_DESC', 'VERSION', 'IMAGE_VERSION', 'RAINBOND_ERROR_REPORTING_DSN',
             'RAINBOND_ERROR_REPORTING_FRONTEND_DSN', 'RAINBOND_ERROR_REPORTING_CONSOLE_DSN',
             'RAINBOND_ERROR_REPORTING_BACKEND_DSN')
CAPTURE_STAGE = '''
FROM ${PYTHON_BASE} AS console-security-curl-inputs
COPY build/os-security/ /console-curl/
RUN python /console-curl/verify_packages.py prepare --lock /console-curl/curl-package-lock.json --role runtime --workspace /out && cp /usr/share/keyrings/debian-archive-keyring.gpg /out/debian-archive-keyring.gpg
FROM sqlite-build AS console-security-session
COPY --from=console-security-control session_probe.c /tmp/console-session.c
RUN cc -DSQLITE_ENABLE_SESSION -DSQLITE_ENABLE_PREUPDATE_HOOK -I/out/usr/local/include /tmp/console-session.c -L/out/usr/local/lib -Wl,-rpath,/usr/local/lib -lsqlite3 -o /console-session-probe
FROM ncurses-build AS console-security-terminfo
COPY --from=console-security-control native.terminfo /tmp/console-native.terminfo
RUN mkdir /console-terminfo && tic -o /console-terminfo /tmp/console-native.terminfo
FROM scratch AS console-security-evidence
COPY --from=console-security-curl-inputs /out /curl
COPY --from=sqlite-build /out/usr/local/share/rainbond-sqlite /sqlite/identity
COPY --from=sqlite-build /out/usr/local/lib /sqlite/lib
COPY --from=sqlite-build /out/usr/local/bin/sqlite3 /sqlite/bin/sqlite3
COPY --from=util-linux-build /out /util
COPY --from=acl-build /out /acl
COPY --from=ncurses-build /out /ncurses
COPY --from=ncurses-build /usr/bin/infocmp /probes/original-infocmp
COPY --from=console-security-session /console-session-probe /probes/sqlite-session
COPY --from=console-security-terminfo /console-terminfo /probes/terminfo
'''


def write(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value)); path.chmod(0o600)


def digest(path):
    return sha(Path(path).read_bytes())


def docker_env():
    names = ('PATH', 'HOME', 'DOCKER_CONFIG', 'DOCKER_HOST', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH', 'BUILDX_BUILDER')
    return {**{name: os.environ[name] for name in names if name in os.environ}, 'BUILDX_METADATA_PROVENANCE': 'disabled'}


def util_source_files(exports,record):
    from platform_console_security import util_source_condition
    policy=json.loads(Path(__file__).with_name('console-util-78409-source-condition.json').read_bytes())
    expected=dict(policy['branch_source_hashes'])
    for patch in policy['approved_maintenance_patches']:expected.update({p:r['after_sha256']for p,r in patch['files'].items()})
    values={name:digest(Path(exports)/'util/source-files'/name)for name in expected}
    util_source_condition(record['source'],values,require_branch=True)
    return values


def command(argv, *, capture=True, cwd=None):
    result = subprocess.run([str(x) for x in argv], cwd=cwd, env=docker_env(), check=True,
                            stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE if capture else None)
    if capture:
        require(len(result.stdout) <= 8 * 1024**2, 'bounded native capture output required')
        return result.stdout


def original_job(env, arch):
    require(env.get('RUNNER_ENVIRONMENT') == 'github-hosted' and env.get('GITHUB_REPOSITORY') == 'goodrain/rainbond',
            'official ephemeral native producer required')
    require(platform.system() == 'Linux' and platform.machine() == {'amd64':'x86_64','arm64':'aarch64'}[arch], 'native Linux host required')
    identity = {'repository': env['GITHUB_REPOSITORY'], 'run_id': int(env['GITHUB_RUN_ID']), 'attempt': int(env['GITHUB_RUN_ATTEMPT']),
                'source_sha': env.get('GITHUB_WORKFLOW_SHA') or env['GITHUB_SHA'], 'workflow_path': '.github/workflows/release.yml'}
    found = []
    for page in range(1, 6):
        rows = producer.github('repos/goodrain/rainbond/actions/runs/' + str(identity['run_id']) + '/attempts/' + str(identity['attempt']) + '/jobs?per_page=100&page=' + str(page))['jobs']
        found += [r for r in rows if r.get('name') == 'native-console-' + arch or r.get('name', '').endswith(' / native-console-' + arch)]
        if len(rows) < 100: break
    require(len(found) == 1 and found[0].get('head_sha') == identity['source_sha'] and type(found[0].get('id')) is int,
            'one exact original native job is required; no synthetic job identity')
    require(found[0].get('run_id')==identity['run_id']and found[0].get('run_attempt')==identity['attempt'], 'native job attempt differs')
    return identity, found[0]['id']


def bake_plan(root, metadata, work, env):
    root, work = Path(root).resolve(), Path(work).resolve()
    recipe = Path(metadata['dockerfile']).resolve()
    require(recipe.is_relative_to(root) and digest(recipe) == metadata['actual_dockerfile_sha256'], 'actual Console recipe changed')
    body = recipe.read_bytes()
    for name in ('sqlite-build', 'util-linux-build', 'ncurses-build', 'acl-build'):
        require(re.search(rb'(?im)^FROM\s+[^\n]+\s+AS\s+' + name.encode() + rb'\s*$', body), 'reviewed native output stage missing: ' + name)
    helpers=json.loads((HERE/'console-os-source-helpers.json').read_bytes())
    for family,expected in helpers.items():
        require(all((root/path).is_file()and not(root/path).is_symlink()and(root/path).resolve().is_relative_to(root)
                    and(root/path).stat().st_size<=1024**2 for path in expected),'bounded real compiler helper files required')
        require({path:digest(root/path)for path in expected}==expected,'reviewed '+family+' helper source changed before native build')
    work.mkdir(mode=0o700, parents=True, exist_ok=False)
    policy=json.loads(Path(__file__).with_name('console-util-78409-source-condition.json').read_bytes())
    source_paths=set(policy['branch_source_hashes'])
    for patch in policy['approved_maintenance_patches']:source_paths.update(patch['files'])
    source_exports=''.join('COPY --from=util-linux-build /util-linux-security/source/util-linux-2.41.6/'+name+' /util/source-files/'+name+'\n'for name in sorted(source_paths))
    capture_recipe = work / 'capture.Dockerfile'; capture_recipe.write_bytes(body + CAPTURE_STAGE.encode()+source_exports.encode())
    args = {name: env.get(name, '') for name in ARGUMENTS}
    require(args['VERSION'] == metadata['version'] and metadata['component'] == 'console', 'normal native version/component differs')
    image_tag = 'docker.io/rainbond/rainbond:' + args['IMAGE_VERSION']
    common = {'context': str(root), 'platforms': ['linux/' + metadata['architecture']], 'args': args}
    outputs = [x.strip() for x in env.get('BUILD_OUTPUTS', '').splitlines() if x.strip()] or ['type=image,push=true']
    require(all(re.match(r'type=(?:image|registry)(?:,|$)', x) for x in outputs), 'normal registry image output required')
    image = {**common, 'dockerfile': str(recipe), 'tags': [image_tag], 'labels': metadata['labels'], 'output': outputs}
    if env.get('CACHE_FROM'): image['cache-from'] = [env['CACHE_FROM']]
    if env.get('CACHE_TO'): image['cache-to'] = [env['CACHE_TO']]
    evidence = {**common, 'dockerfile': str(capture_recipe), 'target': 'console-security-evidence',
                'contexts': {'console-security-control': str(PROBES)}, 'output': ['type=local,dest=' + str(work/'exports')]}
    # One solve group shares the original compiler vertices. The image target still uses its exact original recipe.
    return {'group': {'default': {'targets': ['image', 'evidence']}}, 'target': {'image': image, 'evidence': evidence}}


def output_file(path, relative, arch):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), 'real independent build output required')
    with path.open('rb') as stream: head = stream.read(32)
    require(head[:6] == b'\x7fELF\x02\x01' and int.from_bytes(head[18:20], 'little') == {'amd64':62,'arm64':183}[arch], 'native ELF build output differs')
    return {'path': relative, 'sha256': digest(path), 'size': path.stat().st_size, 'ELF_class': 2,
            'ELF_machine': int.from_bytes(head[18:20], 'little')}


def build(root, metadata_path, work, env):
    metadata = producer.load(metadata_path); arch = metadata['architecture']
    identity, job = original_job(env, arch)
    root, work = Path(root).resolve(), Path(work).resolve()
    plan = bake_plan(root, metadata, work, env)
    bake = work/'bake.json'; write(bake, plan)
    try:
        command(['docker','buildx','bake','--file',bake,'--metadata-file',work/'buildkit.json','--provenance=false',
                 '--push','--allow=fs.read='+str(work),'--allow=fs.read='+str(root),'--allow=fs.read='+str(PROBES),
                 '--allow=fs.write='+str(work)], capture=False)
    finally:
        # The Bake input contains the already-existing DSN build args; it is never an Artifact.
        bake.unlink(missing_ok=True)
    built = producer.load(work/'buildkit.json')['image']
    image_digest = built['containerimage.digest']; config = built['containerimage.config.digest']
    producer.digest(image_digest.removeprefix('sha256:'), 64); producer.digest(config.removeprefix('sha256:'), 64)
    ref = 'docker.io/rainbond/rainbond:' + env['IMAGE_VERSION'] + '@' + image_digest
    command(['docker','pull','--platform','linux/'+arch,ref],capture=False)
    actual = json.loads(command(['docker','image','inspect',ref]))[0]
    require(actual['Id'] == config and actual['Architecture'] == arch and actual['Os'] == 'linux', 'actual final image/config differs')
    subject = {'role':'rainbond','architecture':arch,'image':'docker.io/rainbond/rainbond:'+metadata['version']+'@'+image_digest,
               'native_digest':image_digest,'config_digest':config,'source_commit':metadata['source_commit']}
    common = {'producer':identity,'job_id':job,'subject':subject}
    files = work/'exports'; captures = work/'captures'; captures.mkdir(mode=0o700)
    sources = json.loads((HERE/'console-os-source-helpers.json').read_bytes())
    records = {}
    for family, filename in [('sqlite','sqlite/identity/source-identity.json'),('util','util/build-record.json'),('ncurses','ncurses/build-record.json')]:
        record = producer.load(files/filename); records[family] = record
        helpers = {path:digest(root/path) for path in sources[family]}
        require(helpers == sources[family], 'reviewed '+family+' helper source changed')
        if family == 'sqlite':
            build_record = record['build']; paths = [('sqlite/lib/'+build_record['library_filename'],'lib/'+build_record['library_filename']),('sqlite/bin/sqlite3','bin/sqlite3')]
            require(digest(files/paths[0][0]) == build_record['shared_library_sha256'] and digest(files/paths[1][0]) == build_record['cli_sha256'], 'SQLite build output differs')
        elif family == 'util': paths = [('util/'+name,name) for name in record['artifacts']]
        else: paths = [('ncurses/infocmp','infocmp')]
        outputs = [output_file(files/path,name,arch) for path,name in paths]
        source_files=util_source_files(files,record)if family=='util'else{}
        write(captures/(family+'-build.json'),{**common,'capture_kind':'independent-build-output','record':record,
              'source_helpers':helpers,'output_files':outputs,'source_files':source_files,'capture_recipe_sha256':digest(work/'capture.Dockerfile')})
    import console_acl_evidence as acl
    acl_capture=acl.build_capture(files/'acl',arch);records['acl']=acl_capture['record']
    write(captures/'acl-build.json',{**common,'capture_kind':'independent-build-output',**acl_capture,
          'source_helpers':{p:digest(root/p)for p in sources['acl']},
          'output_files':[output_file(files/'acl'/name,name,arch)for name in acl.OUTPUTS],
          'capture_recipe_sha256':digest(work/'capture.Dockerfile')})
    from console_curl_evidence import capture as capture_curl
    curl,outputs=capture_curl(root,files/'curl',arch);records['curl']=curl
    write(captures/'curl-build.json',{**common,'capture_kind':'independent-build-output','record':curl,
          'source_helpers':{p:digest(root/p)for p in sources['curl']},'output_files':outputs,
          'capture_recipe_sha256':digest(work/'capture.Dockerfile')})
    from console_native_runtime import collect as collect_runtime
    runtime,physical = collect_runtime(ref, config, root, files, work, records, arch, command)
    write(captures/'final-runtime.json',{**common,'capture_kind':'final-native-runtime',**runtime})
    write(captures/'static-scope.json',{**common,'capture_kind':'final-static-rootfs',**physical})
    descriptor = {**common,'source_tree':command(['git','-C',root,'rev-parse','HEAD^{tree}']).decode().strip(),
                  'original_dockerfile_sha256':metadata['original_dockerfile_sha256'],'actual_dockerfile_sha256':metadata['actual_dockerfile_sha256'],
                  'capture_recipe_sha256':digest(work/'capture.Dockerfile'),'capture_files':{p.name:{'sha256':digest(p),'size':p.stat().st_size} for p in captures.iterdir()}}
    write(work/'descriptor.json',descriptor)
    with open(env['GITHUB_OUTPUT'],'a') as stream: stream.write('digest='+image_digest+'\n')


def artifact_ref(env, path, artifact_id, name):
    return {'kind':'github_artifact','repository':env['GITHUB_REPOSITORY'],'run_id':int(env['GITHUB_RUN_ID']),
            'attempt':int(env['GITHUB_RUN_ATTEMPT']),'artifact_id':int(artifact_id),'name':name,'file':Path(path).name,
            'sha256':digest(path),'size':Path(path).stat().st_size}


def bind(work, env):
    work = Path(work); descriptor = producer.load(work/'descriptor.json')
    refs = {name:artifact_ref(env,work/'captures'/name,env['OS_CAPTURE_ARTIFACT_ID'],env['OS_CAPTURE_ARTIFACT_NAME']) for name in descriptor['capture_files']}
    for name, ref in refs.items(): require(all(ref[k] == descriptor['capture_files'][name][k] for k in ('sha256','size')), 'native capture changed before binding')
    value = {k:descriptor[k] for k in ('producer','job_id','subject','source_tree','original_dockerfile_sha256','actual_dockerfile_sha256','capture_recipe_sha256')}
    value.update(schema_version=1,kind='rainbond-console-native-security-evidence',
                 build_records={family:refs[family+'-build.json'] for family in ('sqlite','util','ncurses','curl','acl')if family+'-build.json'in refs},final_runtime=refs['final-runtime.json'],static_scope=refs['static-scope.json'])
    write(work/'envelope'/('console-os-evidence-'+descriptor['subject']['architecture']+'.json'),value)


def failure_site(error):
    """Expose only fixed source coordinates, never command arguments or stderr."""
    allowed = {'console_native_export': {'command','output_file','build','bind','main'},
               'console_native_runtime': {'invoke','wal_check','line','collect'},
               'platform_scan_evidence': {'require','materialize','verify_archive_metadata'},
               'platform_console_scope': {'collect','basic_collect','payload_members'}}
    frames = []; tb = error.__traceback__
    while tb is not None:
        module = tb.tb_frame.f_globals.get('__name__'); name = tb.tb_frame.f_code.co_name
        if module == '__main__': module = 'console_native_export'
        if module in allowed and name in allowed[module] and 0 < tb.tb_lineno <= 10000:
            frames.append({'module': module, 'function': name, 'line': tb.tb_lineno})
        tb = tb.tb_next
    classes = {'ValueError','KeyError','OSError','FileNotFoundError','PermissionError',
               'CalledProcessError','JSONDecodeError','TimeoutError'}
    return {'kind': 'original_console_native_capture_failure', 'source_frames': frames[-8:],
            'exception_type': type(error).__name__ if type(error).__name__ in classes else 'OtherError'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('build','bind','attach','cleanup')); parser.add_argument('--root',default='source')
    parser.add_argument('--metadata'); parser.add_argument('--work',required=True); args = parser.parse_args(); env = os.environ
    raw_work=Path(args.work);work = raw_work.resolve(); runner = Path(env['RUNNER_TEMP']).resolve()
    require(not raw_work.is_symlink() and work.parent==runner and re.fullmatch(r'console-native-security-(?:amd64|arm64)',work.name),
            'exclusive runner temporary directory required')
    if args.command == 'build': build(args.root,args.metadata,work,env)
    elif args.command == 'bind': bind(work,env)
    elif args.command == 'attach':
        row = producer.load(args.metadata); path = work/'envelope'/('console-os-evidence-'+row['architecture']+'.json')
        row['console_os_evidence'] = artifact_ref(env,path,env['OS_ENVELOPE_ARTIFACT_ID'],env['OS_ENVELOPE_ARTIFACT_NAME']); write(args.metadata,row)
    elif work.exists(): shutil.rmtree(work)


if __name__ == '__main__':
    try: main()
    except (ValueError,KeyError,OSError,subprocess.CalledProcessError) as error:
        print(json.dumps(failure_site(error),sort_keys=True),flush=True)
        raise SystemExit('original native Console evidence capture failed; no successful native part emitted') from None
