#!/usr/bin/env python3
"""Compose fixed offline-set metadata and extract its small verified bootstrap only."""
import copy
import json
import math
from pathlib import Path
import shutil
import tarfile

import offline_set as bundle

PUBLIC = 'https://buildpack.rainbond.com/cnb/releases/6d76cd1fd77dcac7/packages'


def require(ok):
    if not ok: raise ValueError('fixed offline delivery source or native acceptance binding rejected')


def asset_url(record,snapshot=None):
    require(isinstance(record, dict) and set(record) == {'name', 'sha256', 'bytes', 'proof_sha256'}
            and isinstance(record['sha256'], str) and bundle.re.fullmatch('[a-f0-9]{64}', record['sha256'])
            and type(record['bytes']) is int and record['bytes'] > 0)
    bundle.name(record['name']); require('/' not in record['name'])
    snapshot=snapshot or bundle.CNB_SNAPSHOT
    require(bundle.re.fullmatch('[a-f0-9]{16}',snapshot))
    return 'https://buildpack.rainbond.com/cnb/releases/'+snapshot+'/packages/'+record['sha256']+'/'+record['name']


def document(published_item, cnb_item, platform_proof_item, bootstrap_proof_items):
    published = json.loads(bundle.read_fixed(published_item)); cnb = json.loads(bundle.read_fixed(cnb_item))
    tag = bundle.legacy.verify_contract(published, cnb, cnb_item['sha256'])
    require(bundle.re.fullmatch('[a-f0-9]{16}',cnb['snapshot'])and set(bootstrap_proof_items) == set(bundle.legacy.ARCHES))
    platform = json.loads(bundle.read_fixed(platform_proof_item)); artifact = platform['artifact']
    require(platform['kind'] == 'platform-oci-source' and platform['architecture'] == 'all'
            and platform['cnb_manifest_sha256'] == cnb_item['sha256'] and platform['platform_provenance_sha256'] == published_item['sha256']
            and platform['full_original_indexes'] is True and platform['image_count'] == 19
            and platform['images'] == {**published['images'], **published['baseline_images']}
            and platform['legacy_oci_verifier_sha256'] == bundle.LEGACY_SHA
            and artifact['name'] == 'rainbond-platform-images-all.tar.zst')
    platform_record = {key: artifact[key] for key in ('name', 'sha256', 'bytes')}
    platform_record['proof_sha256'] = platform_proof_item['sha256']
    require(artifact['url'] == asset_url(platform_record,cnb['snapshot']))
    bootstraps = {}
    for architecture, source in bootstrap_proof_items.items():
        proof = json.loads(bundle.read_fixed(source)); record = proof['bootstrap']
        require(proof['schema_version'] == 1 and proof['test_only']is (cnb.get('offline_continuation',{}).get('input_contract_mode','test')=='test')
                and proof['state'] == 'bootstrap_prepared_native_acceptance_pending' and proof['architecture'] == architecture
                and proof['platform_tag'] == tag and proof['cnb_snapshot'] == cnb['snapshot']
                and proof['published_sha256'] == published_item['sha256'] and proof['cnb_manifest_sha256'] == cnb_item['sha256']
                and proof['adapter_sha256'] == bundle.sha(Path(bundle.__file__))
                and proof['legacy_bundle_helper_sha256'] == bundle.LEGACY_SHA
                and proof['sdk_packages_rebuilt'] is False and proof['sdk_bytes_reuploaded'] == 0
                and proof['requires_postupload_native_acceptance'] is True and proof['ready'] is False
                and record['name'] == tag + '-' + architecture + '-bootstrap.tar.gz')
        bootstraps[architecture] = {**copy.deepcopy(record), 'proof_sha256': source['sha256']}
        asset_url(bootstraps[architecture],cnb['snapshot'])
    return bundle.canonical({'schema_version': 1, 'kind': ('rainbond-platform-test-offline-set'if cnb.get('offline_continuation',{}).get('input_contract_mode','test')=='test'else'rainbond-platform-offline-set'), 'test_only':cnb.get('offline_continuation',{}).get('input_contract_mode','test')=='test',
        'snapshot': cnb['snapshot'], 'platform_tag': tag, 'cnb_manifest_sha256': cnb_item['sha256'],
        'platform_provenance_sha256': published_item['sha256'],
        'artifacts': {'platform_images': platform_record, 'bootstraps': bootstraps}}) + b'\n'


def extract_bootstrap(source, value, architecture, destination):
    require(architecture in bundle.legacy.ARCHES)
    record = value['artifacts']['bootstraps'][architecture]; asset_url(record,value['snapshot'])
    source = bundle.regular(source)
    require(source.stat().st_size == record['bytes'] and bundle.sha(source) == record['sha256'])
    destination = Path(destination).absolute()
    require(not destination.exists() and not any(p.is_symlink() for p in (destination, *destination.parents)))
    root_name = value['platform_tag'] + '-' + architecture
    allowed = {'roi', 'verify-cnb', 'render-check', 'test-install.sh', 'cluster.yaml.example', 'README-test.txt',
               'platform-images.json', 'test-bundle.json', 'SHA256SUMS', 'download-assets.sh',
               'offline-packages/rainbond.tgz', 'offline-packages/cnb-release.json', 'offline-packages/cnb-release.json.sha256'}
    destination.mkdir(mode=0o700); root = destination / root_name; seen = set(); total = 0
    try:
        with tarfile.open(source, 'r|gz') as archive:
            for member in archive:
                name = bundle.name(member.name); parts = Path(name).parts
                require(member.isreg() and not member.issym() and not member.islnk() and member.size >= 0
                        and parts[0] == root_name and len(parts) > 1 and name not in seen and member.mode in (0o644, 0o755))
                relative = '/'.join(parts[1:]); require(relative in allowed)
                total += member.size; require(total <= bundle.MAX_LOCAL + 8 * bundle.MAX_METADATA and len(seen) < 32)
                target = root / relative; target.parent.mkdir(parents=True, exist_ok=True)
                reader = archive.extractfile(member); require(reader is not None)
                with target.open('xb') as output: shutil.copyfileobj(reader, output, 1024**2)
                require(target.stat().st_size == member.size); target.chmod(member.mode); seen.add(name)
        require({'roi', 'verify-cnb', 'test-install.sh', 'cluster.yaml.example', 'README-test.txt',
                 'download-assets.sh', 'test-bundle.json', 'SHA256SUMS', 'offline-packages/rainbond.tgz',
                 'offline-packages/cnb-release.json', 'offline-packages/cnb-release.json.sha256'} <=
                {(name[len(root_name)+1:]if name.startswith(root_name+'/')else name) for name in seen})
        manifest = json.loads((root / 'test-bundle.json').read_bytes())
        require(manifest['architecture'] == architecture and manifest['platform_tag'] == value['platform_tag']
                and manifest['cnb_manifest_sha256'] == value['cnb_manifest_sha256']
                and manifest['platform_provenance_sha256'] == value['platform_provenance_sha256']
                and bundle.sha(root / 'offline-packages/cnb-release.json') == value['cnb_manifest_sha256'])
        for target in ('roi', 'verify-cnb'): bundle.legacy.verify_elf(root / target, architecture)
        return root
    except BaseException:
        shutil.rmtree(destination); raise


def transfer_estimate(missing_bytes, observed_bytes_per_second, *, workers=1, job_seconds=21600, overhead_seconds=900):
    require(type(missing_bytes) is int and missing_bytes >= 0 and type(observed_bytes_per_second) is int and observed_bytes_per_second > 0
            and type(workers) is int and 1 <= workers <= 4 and type(job_seconds) is int and type(overhead_seconds) is int
            and 0 <= overhead_seconds < job_seconds)
    single = math.ceil(missing_bytes / observed_bytes_per_second)
    optimistic = math.ceil(missing_bytes / (observed_bytes_per_second * workers))
    available = job_seconds - overhead_seconds
    return {'missing_bytes': missing_bytes, 'observed_single_channel_bytes_per_second': observed_bytes_per_second,
            'workers': workers, 'single_channel_seconds': single, 'optimistic_parallel_seconds': optimistic,
            'available_job_seconds': available, 'fits_observed_single_channel': single <= available,
            'fits_optimistic_independent_channels': optimistic <= available,
            'assumption': 'parallel throughput is unproven; use actual aggregate measurements before launch'}
