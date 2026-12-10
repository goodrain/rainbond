"""Collect bounded, non-secret evidence of a fresh native standalone installation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys


IMAGE = 'registry.cn-hangzhou.aliyuncs.com/goodrain/rainbond'
ROLES = {'rbd-api': 'rbd-api', 'rbd-app-ui': 'rainbond', 'rbd-mq': 'rbd-mq'}
DIGEST = r'sha256:[a-f0-9]{64}'
COMMIT = r'[a-f0-9]{40}'


def require(value, message):
    if not value:
        raise ValueError(message)


def image_identity(raw, architecture, version):
    require(architecture in ('amd64', 'arm64'), 'unsupported native architecture')
    require(re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release', version), 'formal release version required')
    manifests = json.loads(raw).get('manifests', [])
    children = {}
    for row in manifests:
        platform = row.get('platform', {})
        arch = platform.get('architecture')
        require(platform.get('os') == 'linux' and arch in ('amd64', 'arm64') and arch not in children
                and re.fullmatch(DIGEST, row.get('digest', '')), 'invalid or duplicate standalone platform')
        children[arch] = row['digest']
    require(set(children) == {'amd64', 'arm64'}, 'standalone index must advertise both native architectures')
    return {'tag': IMAGE + ':' + version + '-k3s',
            'index_digest': 'sha256:' + hashlib.sha256(raw).hexdigest(),
            'native_digest': children[architecture],
            'reference': IMAGE + '@' + children[architecture]}


def safe_pods(pods):
    """Exclude environment, volumes, annotations and other potential credentials."""
    result = {'items': []}
    for pod in pods.get('items', []):
        metadata = pod.get('metadata', {})
        status = pod.get('status', {})
        result['items'].append({
            'metadata': {'name': metadata.get('name'), 'uid': metadata.get('uid'),
                         'labels': {'name': (metadata.get('labels') or {}).get('name')}},
            'spec': {'containers': [{key: row.get(key) for key in ('name', 'image')}
                                    for row in pod.get('spec', {}).get('containers', [])]},
            'status': {'phase': status.get('phase'),
                       'conditions': [{key: row.get(key) for key in ('type', 'status')}
                                      for row in status.get('conditions', [])],
                       'containerStatuses': [{key: row.get(key) for key in ('name', 'ready', 'imageID')}
                                             for row in status.get('containerStatuses', [])]}})
    return result


def installed_pods(pods, version):
    result = {role: [] for role in ROLES}
    for pod in safe_pods(pods)['items']:
        role = (pod['metadata'].get('labels') or {}).get('name')
        if role not in ROLES:
            continue
        status = pod['status']
        require(pod['metadata'].get('uid') and status.get('phase') == 'Running'
                and any(row.get('type') == 'Ready' and row.get('status') == 'True'
                        for row in status.get('conditions', [])), 'installed workload must have a Ready pod UID')
        containers = pod['spec']['containers']
        states = {row['name']: row for row in status['containerStatuses']}
        require(containers and len(states) == len(containers), 'actual installed container status missing')
        for container in containers:
            row = states.get(container['name'], {})
            require(row.get('ready') is True and re.search(DIGEST + '$', row.get('imageID') or ''),
                    'installed containers must be Ready with actual imageIDs')
            if container['name'] == role:
                require(re.search('/' + re.escape(ROLES[role]) + ':' + re.escape(version)
                                  + r'(?:-esgz)?(?:@' + DIGEST + r')?$', container['image'] or ''),
                        'installed workload is not the release candidate')
        require(any(row['name'] == role for row in containers), 'installed primary workload container missing')
        result[role].append(pod)
    require(all(result.values()), 'actual API, Console and MQ pods required')
    return result


def receipt(index, pods, console, api_response, environment, image_config, installer_identity=None, installation=None):
    version = environment['VERSION']
    running = console.get('data', {}).get('bean', {}).get('version', {}).get('value', '')
    require(running == version or running.startswith(version + '-'), 'Console reports another release version')
    require(api_response.strip() == b'ok', 'actual API readiness endpoint did not pass')
    source = environment.get('GITHUB_WORKFLOW_SHA') or environment['GITHUB_SHA']
    console_sha, chart_sha = environment['CONSOLE_SHA'], environment['CHART_SHA']
    require(all(re.fullmatch(COMMIT, sha) for sha in (source, console_sha, chart_sha)), 'exact source commits required')
    labels = image_config.get('Config', {}).get('Labels') or {}
    require(image_config.get('Os') == 'linux' and image_config.get('Architecture') == environment['ARCH']
            and labels.get('org.opencontainers.image.revision') == console_sha
            and labels.get('io.rainbond.chart.revision') == chart_sha, 'actual standalone image source or native architecture differs')
    installer_identity=installer_identity or {};installation=installation or {}
    expected_producer={'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
        'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'source_sha':source,'workflow_path':'.github/workflows/release.yml'}
    require(installer_identity.get('kind')=='rainbond-installer-identity'
        and installer_identity.get('producer')==expected_producer and installer_identity.get('version')==version,
        'actual public installer identity belongs to another producer')
    expected_execution=installer_execution(installation.get('expected_image_id',''),installation.get('actual_image_id',''),installer_identity)
    require(installation==expected_execution,'actual successful public installer execution evidence required')
    return {'schema_version': 1, 'kind': 'rainbond-standalone-install-smoke', 'ready': True,
            'test_only': False, 'platform_deployed': True, 'actual_install_executed': True,
            'installer_executed': True, 'entrypoints_sha256': installer_identity['entrypoints_sha256'],
            'installer_sha256': installer_identity['install_script_sha256'],
            'architecture': environment['ARCH'], 'version': version, 'console_version': running,
            'console_reachable': True, 'api_reachable': True, 'standalone_chart_sha': chart_sha,
            'console_sha': console_sha, 'image': image_identity(index, environment['ARCH'], version),
            'producer': {'repository': environment['GITHUB_REPOSITORY'],
                         'run_id': int(environment['GITHUB_RUN_ID']), 'attempt': int(environment['GITHUB_RUN_ATTEMPT']),
                         'source_sha': source}, 'pods': installed_pods(pods, version)}


def validate_installer_bundle(directory, reference, proof):
    import release_entrypoints as entrypoints
    from dev_build_proof import sha
    root=Path(directory)
    require(root.is_dir()and not root.is_symlink(),'original installer bundle directory required')
    expected=entrypoints.file_names(proof['tag'])|{'entrypoints.json'}
    require({path.name for path in root.iterdir()}==expected,'original installer bundle file set differs')
    files={}
    for name in expected:
        path=root/name
        require(path.is_file()and not path.is_symlink()and path.stat().st_size<=entrypoints.MAX_FILE,
            'original installer bundle file exceeds bounds')
        files[name]=path.read_bytes()
    raw=files.pop('entrypoints.json');value=json.loads(raw)
    require(value.get('ready')is True and value.get('test_only')is False,'real original installer bundle required')
    expected_manifest=entrypoints.manifest(reference,proof,files,value.get('feed_base_sha256'),value.get('published_at'))
    require(value==expected_manifest,'original installer bundle source or file hashes differ')
    return {'schema_version':1,'kind':'rainbond-installer-identity','producer':proof['producer'],
        'version':proof['tag'],'entrypoints_sha256':sha(raw),'install_script_sha256':sha(files['install.sh'])}


def installer_execution(expected_image_id, actual_image_id, identity):
    require(re.fullmatch(DIGEST,expected_image_id)and actual_image_id==expected_image_id,
        'public installer running container differs from the pre-pulled native image')
    require(all(re.fullmatch(r'[a-f0-9]{64}',identity.get(key,''))for key in ('entrypoints_sha256','install_script_sha256')),
        'original public installer file identity missing')
    return {'schema_version':1,'kind':'rainbond-public-installer-execution','installer_executed':True,'installer_exit_code':0,
        'entrypoints_sha256':identity['entrypoints_sha256'],'install_script_sha256':identity['install_script_sha256'],
        'expected_image_id':expected_image_id,'actual_image_id':actual_image_id}


def pin_chart(dockerfile, sha):
    require(re.fullmatch(COMMIT, sha), 'exact standalone chart commit required')
    original = 'git clone --depth=1 -b V6-k3s https://github.com/goodrain/rainbond-chart.git'
    require(dockerfile.count(original) == 1, 'unexpected standalone Dockerfile chart source')
    return dockerfile.replace(original, 'git init rainbond-chart && '
        'git -C rainbond-chart remote add origin https://github.com/goodrain/rainbond-chart.git && '
        'git -C rainbond-chart fetch --depth=1 origin ' + sha + ' && '
        'git -C rainbond-chart checkout --detach FETCH_HEAD')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['image', 'pods', 'receipt', 'pin-chart', 'installer', 'installed-image'])
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--dockerfile', type=Path)
    parser.add_argument('--chart-sha')
    parser.add_argument('--bundle', type=Path)
    args = parser.parse_args()
    if args.command == 'pin-chart':
        print(pin_chart(args.dockerfile.read_text(), args.chart_sha), end='')
    elif args.command == 'pods':
        print(json.dumps(safe_pods(json.load(sys.stdin)), sort_keys=True))
    elif args.command == 'installer':
        import esgz_proof
        reader=esgz_proof.offline_inputs.Resolver(args.directory/'original-producer',os.environ)
        reference,proof,_=esgz_proof.current_producer(os.environ['PRODUCER_REF_AP'],os.environ['VERSION'],os.environ,reader)
        value=validate_installer_bundle(args.bundle,reference,proof)
        (args.directory/'installer-identity.json').write_text(json.dumps(value,sort_keys=True)+'\n')
    elif args.command == 'installed-image':
        identity=json.loads((args.directory/'installer-identity.json').read_bytes())
        value=installer_execution((args.directory/'native-image-id.txt').read_text().strip(),
            (args.directory/'container-image-id.txt').read_text().strip(),identity)
        (args.directory/'installer-execution.json').write_text(json.dumps(value,sort_keys=True)+'\n')
    elif args.command == 'image':
        value = image_identity((args.directory / 'standalone-index.json').read_bytes(), os.environ['ARCH'], os.environ['VERSION'])
        (args.directory / 'image-identity.json').write_text(json.dumps(value, sort_keys=True) + '\n')
        print(value['reference'])
    else:
        def read(name):
            return json.loads((args.directory / name).read_bytes())
        value = receipt((args.directory / 'standalone-index.json').read_bytes(), read('pods.json'),
                        read('console-info.json'), (args.directory / 'api-ready.txt').read_bytes(),
                        os.environ, read('image-config.json'), read('installer-identity.json'), read('installer-execution.json'))
        (args.directory / 'install-smoke.json').write_text(json.dumps(value, sort_keys=True) + '\n')


if __name__ == '__main__':
    try:
        main()
    except (KeyError, OSError, ValueError) as error:
        raise SystemExit('standalone installation evidence rejected: ' + str(error)) from None
