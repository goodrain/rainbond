"""Exactly the reviewed Curl backports pins and two advisory rows; no version exemption."""
import importlib.util
import json
from pathlib import Path

from dev_build_proof import canonical, require, sha

CVES = {'CVE-2026-12064', 'CVE-2026-8458'}
KEYRING_SHA256 = '506b815cbb32d9b6066b4a2aa524071e071761e7e7f68c3ac74f3061ba852017'


def invariant(lock):
    value={k:v for k,v in lock.items()if k not in('metadata_sha256','inrelease_sha256','indexes')}
    value['indexes']={a:{k:v for k,v in row.items()if k not in('sha256','size')}for a,row in lock['indexes'].items()}
    return value


def capture(root, exports, architecture):
    root=Path(root);exports=Path(exports)
    lock_path=root/'build/os-security/curl-package-lock.json';lock=json.loads(lock_path.read_bytes())
    policy=json.loads(Path(__file__).with_name('console-curl-package-policy.json').read_bytes())
    require(invariant(lock)==policy['lock_policy'],'Curl exact reviewed package/source/deb policy differs')
    path=root/'build/os-security/verify_packages.py'
    pins=json.loads(Path(__file__).with_name('console-os-source-helpers.json').read_bytes())['curl']
    require(sha(path.read_bytes())==pins['build/os-security/verify_packages.py'],'reviewed Curl verifier changed')
    spec=importlib.util.spec_from_file_location('reviewed_curl_package_bytes',path);helper=importlib.util.module_from_spec(spec);spec.loader.exec_module(helper)
    manifest=json.loads((exports/'prepared-inputs.json').read_bytes())
    require(manifest['group']=='curl'and manifest['role']=='runtime'and manifest['architecture']==architecture
            and manifest['lock_sha256']==sha(lock_path.read_bytes()),'independent Curl snapshot belongs to another source')
    packages=[r for r in lock['packages'][architecture]if r['Package']in lock['package_sets']['runtime']]
    require(manifest['packages']==packages,'independent Curl selected package set differs')
    payload=[];debs={}
    for package in packages:
        path=exports/'debs'/(package['Package']+'.deb')
        require(path.is_file()and path.stat().st_size==int(package['Size'])and sha(path.read_bytes())==package['SHA256'],
                'independent public deb bytes differ from fixed lock')
        payload+=helper.verify_deb(path,package,architecture)
        debs[package['Package']]={'sha256':sha(path.read_bytes()),'size':path.stat().st_size}
    require(payload==manifest['payload'],'independent deb payload does not match prepared snapshot')
    keyring=exports/'debian-archive-keyring.gpg';log=exports/'signature-verification.log'
    require(sha(keyring.read_bytes())==KEYRING_SHA256,'Curl public signature authority changed')
    authentication=manifest['authentication'];index=lock['indexes'][architecture]
    require(authentication['inrelease_sha256']==lock['inrelease_sha256']==lock['metadata_sha256']
            and authentication['compressed_index_sha256']==index['sha256']
            and authentication['verification_log_sha256']==sha(log.read_bytes()),'Curl signed snapshot receipt differs')
    outputs=[{'path':r['path'],'sha256':r['sha256'],'size':r['size'],'ELF_class':2,
              'ELF_machine':{'amd64':62,'arm64':183}[architecture]}for r in payload if r.get('ELF')]
    return {'lock':lock,'lock_raw_json':lock_path.read_text(),'prepared':manifest,'deb_files':debs,'payload':payload,
            'keyring_sha256':KEYRING_SHA256,'signature_verification_log':log.read_text()},outputs


def validate(record, installed, scope, architecture):
    policy=json.loads(Path(__file__).with_name('console-curl-package-policy.json').read_bytes());lock=record['lock'];prepared=record['prepared']
    require(invariant(lock)==policy['lock_policy']and prepared['architecture']==architecture and prepared['role']=='runtime'
            and prepared['group']=='curl'and prepared['lock_sha256']==installed['lock_sha256'], 'exact Curl signed package receipt required')
    require(record['keyring_sha256']==KEYRING_SHA256 and prepared['authentication']==installed['authenticated_inputs'], 'Curl native signature/source binding differs')
    expected={r['Package']:r for r in lock['packages'][architecture]if r['Package']in lock['package_sets']['runtime']}
    require(json.loads(record['lock_raw_json'])==lock and sha(record['lock_raw_json'].encode())==prepared['lock_sha256'], 'original Curl lock bytes differ')
    auth=prepared['authentication'];log=record['signature_verification_log']
    require(auth['inrelease_sha256']==lock['inrelease_sha256']==lock['metadata_sha256']
            and auth['compressed_index_sha256']==lock['indexes'][architecture]['sha256']
            and auth['verification_log_sha256']==sha(log.encode())
            and not any(line.startswith(('Err:','W:','E:'))for line in log.splitlines()), 'Curl signed snapshot authentication differs')
    require(installed['packages']==prepared['packages']==list(expected.values())and set(record['deb_files'])==set(expected),'Curl package identities differ')
    require(all(row['sha256']==expected[name]['SHA256']and row['size']==int(expected[name]['Size'])for name,row in record['deb_files'].items()), 'Curl exact deb digest/size missing')
    require(prepared['payload']==record['payload']and installed['raw_or_dpkg_versions_falsified']is False,'Curl payload or honest package labels differ')
    rows={r['path']:r for r in scope['complete_rootfs_inventory']}
    for item in record['payload']:
        if not item['verify_installed_code']:continue
        row=rows.get(item['path'],{})
        if 'symlink'in item:
            import posixpath
            target=posixpath.normpath(item['symlink'].lstrip('/')if item['symlink'].startswith('/')else posixpath.join(posixpath.dirname(item['path']),item['symlink']))
            require(row.get('export',{}).get('kind')=='symlink'and row['export']['target']==target,'Curl lookup alias differs')
        else:
            require(row.get('sha256')==item['sha256']and row.get('bytes')==item['size']and row['export']['mode']==item['mode']
                    and row['export']['uid']==row['export']['gid']==0,'Curl actual installed package bytes or metadata differ')
    known={r['sha256']for r in record['payload']if r.get('ELF')}
    for row in scope['all_ELF_files']:
        if any(name.startswith(('libcurl.so','libnghttp3.so','libngtcp2.so','libngtcp2_crypto'))for name in row['soname'])or Path(row['path']).name=='curl':
            require(row['sha256']in known,'extra Curl or dependency ELF provider is unresolved')
    cli=installed['CLI'];require(cli['path']=='/usr/bin/curl'and cli['sha256']==rows['usr/bin/curl']['sha256'],'Curl actual CLI bytes differ')
    require(installed['loaded_libraries']and all(rows.get(r['path'].lstrip('/'),{}).get('sha256')==r['sha256']and r['sha256']in known for r in installed['loaded_libraries']),
            'Curl actual loaded library bytes differ')
    require(installed['client_library_version'].startswith('libcurl/8.23.0 '),'Curl fixed-source library condition differs')
    return True
