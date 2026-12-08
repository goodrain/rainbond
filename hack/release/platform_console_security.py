"""Specific Console source/byte/loader joins; absent native evidence stays unknown."""
import json
import posixpath
from pathlib import Path
import re
import sys

sys.path.append(str(Path(__file__).resolve().parents[1] / 'cnb-release'))

import continuation_contract as c
import platform_scan_evidence as e
import platform_console_scope as scope_api
import console_curl_evidence as curl_evidence
import console_acl_evidence as acl_evidence

scope_api.FEATURES.update({
    'SQLite_provider': re.compile(rb'sqlite(?:3)?_(?:libversion|sourceid|open_v2|version|source_id)'),
    'libmount_provider': re.compile(rb'mnt_(?:get_library_version|new_context)'),
    'infocmp_provider': re.compile(rb'\binfocmp\b'),
    'PackageIndex_lead': re.compile(rb'\bclass\s+PackageIndex\b|\bpackage_index\b'),
})

SQLITE = {'CVE-2026-119373', 'CVE-2026-119374', 'CVE-2026-119379'}
UTIL = {'CVE-2026-76642', 'CVE-2026-78408', 'CVE-2026-78410'}
CONDITIONS = {'CVE-2026-78409', 'CVE-2026-16742', 'CVE-2026-9538', 'CVE-2025-47273'}
NCURSES = 'CVE-2025-69720'
REVIEWED = SQLITE | UTIL | CONDITIONS | {NCURSES,acl_evidence.CVE} | curl_evidence.CVES
PROVENANCE = {
    'sqlite': 'usr/local/share/rainbond-sqlite/actual-code-provenance.json',
    'util': 'usr/local/share/rainbond-util-linux/actual-code-provenance.json',
    'ncurses': 'usr/local/share/rainbond-ncurses/actual-code-provenance.json',
    'curl':'usr/local/share/rainbond-os-security/curl-installed-provenance.json',
    'acl':'usr/local/share/rainbond-acl/actual-code-provenance.json',
}
SQLITE_ARCHIVE = '387e7f6cad4797b17848c07d453dc6606917bb356a6cfe5a3abafd38c240c71b'
UTIL_ARCHIVE = 'e596083744e746be7d2823b62b43f4418dd7bf56303b4dc09e6fe8112fe3d7ed'
UTIL_SIGNER = 'B0C64D14301CC6EFAEDF60E4E4B71D5EEC39C284'


def util_source_condition(source, source_files=None, require_branch=False):
    policy=json.loads(Path(__file__).with_name('console-util-78409-source-condition.json').read_bytes())
    e.require(source.get('version')==policy['version']and source.get('archive_sha256')==policy['archive_sha256']
              and source.get('authenticated_signing_fingerprint')==policy['signer'], 'exact signed util source tuple required')
    patches=source.get('reviewed_source_patches',[])
    if source.get('source_was_patched')is True:
        e.require(patches==policy['approved_maintenance_patches'], 'util maintenance patch set or exact file hashes differ')
    else:
        e.require(source.get('source_was_patched')is False and not patches, 'unreported util source patch')
    if require_branch:
        e.require(source.get('source_was_patched')is True and patches==policy['approved_maintenance_patches'], '78409 reviewed maintenance source tuple missing')
        expected=dict(policy['branch_source_hashes'])
        for patch in patches:expected.update({name:row['after_sha256']for name,row in patch['files'].items()})
        e.require(source_files==expected, '78409 actual branch source bytes missing or changed')
    return True


def image_binding(subject):
    return {k: subject[k] for k in ('role', 'architecture', 'image', 'native_digest', 'config_digest', 'source_commit')}


def metadata_map(metadata):
    result = {}
    for row in metadata['entries']:
        target = row.get('link_target')
        if target is not None:
            target = posixpath.normpath(target.lstrip('/') if target.startswith('/') or row['type'] == 'hardlink'
                                       else posixpath.join(posixpath.dirname(row['path']), target))
            target = e.relative(target)
        result[row['path']] = {'kind': row['type'], 'mode': int(row['archive_mode'], 8),
                               'uid': row['uid'], 'gid': row['gid'], **({'target': target} if target is not None else {})}
    return result


def physical_projection(value):
    """Stable physical join across two exports; original tar headers remain separately bound."""
    rows=[]
    for row in value['complete_rootfs_inventory']:
        source=row['export'];kind=source['kind'];item={'path':row['path'],'mode':source['mode'],'uid':source['uid'],'gid':source['gid']}
        if kind in ('file','hardlink'):item.update(type='payload',sha256=row['sha256'],size=row['bytes'])
        elif kind=='symlink':item.update(type='symlink',target=source['target'])
        else:item['type']='directory'
        rows.append(item)
    return e.sha(e.canonical(sorted(rows,key=lambda r:r['path'])))


def collect(root, subject, metadata):
    count = sum(row['path'] != '.' for row in metadata['entries'])
    e.verify_archive_metadata(metadata, subject, metadata['merged_tar_sha256'], metadata['merged_tree_sha256'], count)
    e.require(subject['role'] == 'rainbond' and subject['architecture'] in ('amd64', 'arm64'), 'Console native scope required')
    source = {'config_digest': subject['config_digest'], 'export_archive_sha256': metadata['merged_tar_sha256'],
              'metadata_sha256': e.sha(e.canonical(metadata)), 'entries': metadata_map(metadata)}
    value = scope_api.collect(root, source)
    os_release = Path(root) / 'etc/os-release'
    e.require(os_release.is_file() and os_release.resolve().is_relative_to(Path(root).resolve())
              and os_release.stat().st_size <= 32768, 'bounded actual OS release required')
    value['os_release_path'] = str(os_release.resolve().relative_to(Path(root).resolve()))
    value['os_release_raw'] = os_release.read_text()
    value['subject'] = image_binding(subject)
    value['merged_tree_sha256'] = metadata['merged_tree_sha256']
    value['installer_provenance'] = {}
    for family, relative in PROVENANCE.items():
        path = Path(root) / relative
        if not path.exists():
            continue
        e.require(path.is_file() and path.resolve().is_relative_to(Path(root).resolve())
                  and path.stat().st_size <= 4 * 1024**2, 'bounded in-image OS provenance required')
        body = path.read_bytes()
        value['installer_provenance'][family] = {'path': relative, 'sha256': e.sha(body), 'raw_json': body.decode(), 'value': json.loads(body)}
    value['ACL_lead_classifications']=acl_evidence.classify_leads(root,value)
    validate_scope(value, subject, metadata)
    return value


def validate_scope(value, subject, metadata):
    e.require(subject['role'] == 'rainbond' and subject['architecture'] in ('amd64', 'arm64'), 'Console native scope required')
    e.require(value.get('subject') == image_binding(subject)
              and value.get('archive_metadata_sha256') == e.sha(e.canonical(metadata))
              and value.get('export_archive_sha256') == metadata['merged_tar_sha256']
              and value.get('merged_tree_sha256') == metadata['merged_tree_sha256']
              and value.get('application_or_collected_ELF_executed') is False, 'Console physical scope binding differs')
    rows = value.get('complete_rootfs_inventory', [])
    originals = {row['path']: row for row in metadata['entries']}
    e.require(len(rows) == len(originals) and {r['path'] for r in rows} == set(originals), 'complete original rootfs census required')
    normalized = metadata_map(metadata)
    by_path = {row['path']: row for row in rows}
    release = dict(line.split('=', 1) for line in value['os_release_raw'].splitlines() if '=' in line)
    e.require(release.get('ID', '').strip('"') == 'debian' and release.get('VERSION_CODENAME', '').strip('"') == 'trixie'
              and by_path.get(value['os_release_path'], {}).get('sha256') == e.sha(value['os_release_raw'].encode()),
              'only the actual reviewed Debian Trixie Console subject is eligible')
    for path, original in originals.items():
        row = by_path[path]
        e.require(row.get('export') == normalized[path], 'original rootfs metadata changed in Console census')
        if original['type'] == 'file':
            e.require(row.get('sha256') == original['sha256'] and row.get('bytes') == original['bytes'], 'physical Console payload differs')
        if original['type'] == 'hardlink':
            seen = {path}
            target = normalized[path]['target']
            while originals.get(target, {}).get('type') == 'hardlink':
                e.require(target not in seen, 'original hardlink cycle')
                seen.add(target)
                target = normalized[target]['target']
            source = originals.get(target, {})
            e.require(source.get('type') == 'file' and row.get('sha256') == source['sha256']
                      and all(original[k] == source[k] for k in ('archive_mode', 'uid', 'gid')), 'hardlink payload or original metadata differs')
    elfs = value.get('all_ELF_files', [])
    expected_elfs = {r['path'] for r in rows if r.get('elf_magic')}
    e.require(len(elfs) == len(expected_elfs) == value.get('all_ELF_count')
              and {r['path'] for r in elfs} == expected_elfs, 'full ELF-by-magic census differs')
    for elf in elfs:
        row = by_path[elf['path']]
        e.require(elf['sha256'] == row['sha256'] and elf['source_export'] == row['export'], 'ELF source payload/header differs')
    for record in value.get('installer_provenance', {}).values():
        row = by_path.get(record['path'], {})
        e.require(row.get('sha256') == record['sha256'] == e.sha(record['raw_json'].encode())
                  and json.loads(record['raw_json']) == record['value'], 'in-image OS provenance file differs')
    return True


def raw_rows(raw, raw_sha):
    result = []
    for number, target in enumerate(raw.get('Results', [])):
        for index, finding in enumerate(target.get('Vulnerabilities') or []):
            if finding.get('VulnerabilityID') not in REVIEWED:
                continue
            result.append({'raw_sha256': raw_sha, 'pointer': f'/Results/{number}/Vulnerabilities/{index}',
                           'target': target.get('Target'), 'class': target.get('Class'), 'type': target.get('Type'),
                           'finding': finding})
    return result


def original_native(proof, subject, read, native_jobs):
    key = 'rainbond/' + subject['architecture']
    ref = proof['native_parts'][key]
    body = read(ref)
    e.require(e.sha(body) == ref['sha256'] and len(body) == ref['size'], 'original Console native part differs')
    part = json.loads(body)
    checkout = part.get('checkout', {})
    e.require(part.get('kind') == 'rainbond-platform-native-part' and part.get('producer') == proof['producer']
              and part.get('job_id') == native_jobs[key] and part.get('role') == 'rainbond'
              and part.get('architecture') == subject['architecture'] and checkout.get('kind') == 'git'
              and checkout.get('repository', '').removesuffix('.git') == 'https://github.com/goodrain/rainbond-console'
              and checkout.get('commit') == subject['source_commit'], 'same-producer Console native authority required')
    for field in ('original_dockerfile_sha256', 'actual_dockerfile_sha256'):
        e.require(e.SHA256.fullmatch(part.get(field, '')), 'Console original/actual recipe missing')
    # Console's reviewed UI/chart/SDK rewrite is allowed; unlike Go recipes the two hashes may differ.
    e.require(part.get('console_inputs'), 'approved Console source asset binding missing')
    references=[r for r in proof.get('metadata',{}).values()if r.get('file')=='console-os-evidence-'+subject['architecture']+'.json']
    if not references:
        return None
    e.require(len(references)==1,'one original Console evidence envelope required')
    reference=references[0]
    def capture(ref,max_bytes=4*1024**2):
        c.validate_ref(ref,max_bytes=max_bytes)
        e.require(ref['kind'] == 'github_artifact' and ref['repository'] == proof['producer']['repository']
                  and ref['run_id'] == proof['producer']['run_id'] and ref['attempt'] == proof['producer']['attempt'],
                  'Console evidence must use the same original producer attempt')
        raw = read(ref, file_limit=max_bytes)
        e.require(e.sha(raw) == ref['sha256'] and len(raw) == ref['size'], 'original native Console capture differs')
        value = json.loads(raw)
        e.require(value.get('producer') == proof['producer'] and value.get('job_id') == native_jobs[key]
                  and value.get('subject') == image_binding(subject), 'native Console capture belongs to another job/image')
        return value
    bundle = capture(reference)
    e.require(bundle.get('kind') == 'rainbond-console-native-security-evidence' and bundle.get('schema_version') == 1
              and re.fullmatch('[a-f0-9]{40}', bundle.get('source_tree', '')), 'native Console evidence envelope missing')
    e.require(all(bundle.get(k) == part[k] for k in ('original_dockerfile_sha256', 'actual_dockerfile_sha256')),
              'Console capture source recipe differs')
    records = {}; outputs = {}; source_files={}; acl_capture=None
    for family, ref in bundle.get('build_records', {}).items():
        e.require(family in PROVENANCE, 'unreviewed Console build family')
        record = capture(ref)
        e.require(record.get('capture_kind') == 'independent-build-output', 'in-image JSON is not build output authority')
        helpers=json.loads(Path(__file__).with_name('console-os-source-helpers.json').read_bytes())
        e.require(record.get('source_helpers')==helpers[family], 'native compiler helper source differs from reviewed source')
        e.require(record.get('capture_recipe_sha256')==bundle.get('capture_recipe_sha256')
                  and e.SHA256.fullmatch(bundle.get('capture_recipe_sha256','')), 'capture recipe is not bound independently from the image recipe')
        files = record.get('output_files', [])
        e.require(files and len(files) <= 128 and len({r['path'] for r in files}) == len(files), 'complete bounded native build output manifest required')
        for row in files:
            e.relative(row['path'])
            e.require(e.SHA256.fullmatch(row.get('sha256', '')) and type(row.get('size')) is int and row['size'] > 0
                      and row.get('ELF_class') == 2 and row.get('ELF_machine') == {'amd64':62,'arm64':183}[subject['architecture']],
                      'native build output bytes/size/ELF identity missing')
        if family=='acl':acl_capture=record
        records[family] = record['record']
        outputs[family] = files
        source_files[family]=record.get('source_files',{})
    runtime = capture(bundle['final_runtime']) if bundle.get('final_runtime') else None
    if runtime is not None:
        e.require(runtime.get('capture_kind') == 'final-native-runtime', 'final native runtime capture required')
    physical = capture(bundle['static_scope'],32*1024**2) if bundle.get('static_scope') else None
    if physical is not None:
        e.require(physical.get('capture_kind')=='final-static-rootfs','original native static export required')
        metadata=physical['archive_metadata']
        e.verify_archive_metadata(metadata,metadata['subject'],metadata['merged_tar_sha256'],metadata['merged_tree_sha256'],
                                  sum(row['path']!='.'for row in metadata['entries']))
        validate_scope(physical['scope'],subject,metadata)
    return {'build_records': records, 'build_outputs': outputs,'source_files':source_files, 'runtime': runtime, 'physical':physical,'bundle': bundle,'acl_capture':acl_capture}


def sqlite_runpath(scope,path,expected,context,elfs):
    record,installed,loader=context
    selected=json.loads(Path(__file__).with_name('console-sqlite-source-identity.json').read_bytes())
    e.require(all(record[k]==selected[k]for k in('version','source_archive_sha256','source_archive_sha3_256','source_id'))
              and record['build']['os']=='Linux'and installed['build']==record['build'],'reviewed native SQLite source context required for RUNPATH')
    build=record['build'];library='usr/local/lib/'+e.relative(build['library_filename'])
    e.require('/'not in build['library_filename'],'one native SQLite library filename required')
    libraries={library,*[e.relative(r['path'])for r in installed['repaired_distro_files']if r['package_owner']=='libsqlite3-0']}
    allowed={**{p:build['shared_library_sha256']for p in libraries},'usr/bin/sqlite3':build['cli_sha256'],'usr/local/bin/sqlite3':build['cli_sha256']}
    e.require(path in allowed and expected==allowed[path],'RUNPATH is only reviewed SQLite library/CLI output')
    for row in elfs:
        lines=[line for line in row['readelf_metadata']if'RPATH'in line or'RUNPATH'in line]
        tags=[re.search(r'\((RPATH|RUNPATH)\).*\[([^\]]*)\]',line)for line in lines]
        e.require(len(tags)==1 and tags[0]is not None and tags[0].groups()==('RUNPATH','/usr/local/lib'),
                  'only the exact absolute SQLite RUNPATH is reviewed')
    rows={r['path']:r for r in scope['complete_rootfs_inventory']}
    chain=loader.get('directory_chain',{})
    e.require(set(chain)=={'/','/usr','/usr/local','/usr/local/lib'},'trusted final native SQLite directory-chain receipt missing')
    for directory,fact in chain.items():
        e.require(fact.get('source')=='final-native-readonly-lstat'and fact.get('kind')=='directory'
                  and fact.get('resolved_path')==directory and type(fact.get('mode'))is int
                  and 0<=fact['mode']<=0o7777 and type(fact.get('uid'))is int and type(fact.get('gid'))is int
                  and fact['uid']==fact['gid']==0 and not(fact['mode']&0o022),
                  'SQLite RUNPATH parent is not a protected root-owned directory')
        exported=rows.get(directory.lstrip('/')or'.')
        if exported is None:
            e.require(directory=='/','SQLite RUNPATH parent export metadata missing')
        else:
            original=exported['export']
            e.require(original['kind']=='directory'and all(original[k]==fact[k]for k in('mode','uid','gid')),
                      'SQLite RUNPATH directory export differs from native lstat')
    manifest=build['payload_files'];actual=rows.get(library,{})
    e.require(actual.get('sha256')==build['shared_library_sha256']and actual.get('bytes')==build['shared_library_size'],
              'SQLite RUNPATH selected source payload differs')
    payload_permissions(actual,manifest['lib/'+build['library_filename']]['mode'],0,0)
    target=rows.get(path,{})
    target=rows.get(target.get('resolved_path'),target)
    expected_mode=0o755 if path in('usr/bin/sqlite3','usr/local/bin/sqlite3')else manifest['lib/'+build['library_filename']]['mode']if path==library else 0o644
    payload_permissions(target,expected_mode,0,0)
    for alias in('lib/libsqlite3.so','lib/libsqlite3.so.0'):
        expected_alias=manifest[alias];exported=rows.get('usr/local/'+alias,{})
        e.require(expected_alias.get('symlink')==build['library_filename']and exported.get('resolved_path')==library
                  and exported.get('export',{}).get('kind')=='symlink'and exported['export']['target']==library,
                  'SQLite RUNPATH lookup alias leaves the sole reviewed prefix provider')
    providers=[r for r in scope['all_ELF_files']if'libsqlite3.so.0'in r['soname']or Path(r['path']).name.startswith('libsqlite3.so')]
    e.require({r['path']for r in providers if r['path'].startswith('usr/local/lib/')}=={library}
              and all(r['path']in libraries and r['sha256']==build['shared_library_sha256']for r in providers),
              'SQLite RUNPATH has an additional or unreviewed provider')
    mapped=loader.get('fresh_actual_image_loaded_libraries',[])
    e.require(loader.get('source_id')==record['source_id']and loader.get('loader_environment')=={}and mapped,
              'trusted normal SQLite loader receipt missing')
    for item in mapped:
        node=rows.get(e.relative(item['path']),{})
        canonical=node.get('resolved_path',node.get('path'))
        e.require(canonical==library and item['sha256']==build['shared_library_sha256']and node.get('sha256')==item['sha256'],
                  'actual SQLite loader did not map the sole reviewed RUNPATH provider')


def payload(scope, path, expected, arch, sqlite_context=None):
    path = e.relative(path)
    rows = {r['path']: r for r in scope['complete_rootfs_inventory']}
    row = rows.get(path, {})
    if not row:
        aliases = [r['canonical'] for r in scope.get('ELF_logical_aliases', []) if r['alias'] == path]
        e.require(len(set(aliases)) == 1, 'logical OS provider alias missing or ambiguous')
        row = rows[aliases[0]]
    resolved = row.get('resolved_path', path)
    actual = rows.get(resolved, row)
    e.require(actual.get('sha256') == expected and e.SHA256.fullmatch(expected or ''), 'actual final OS payload differs')
    elfs = [r for r in scope['all_ELF_files'] if r['path'] == path or r['resolved_path'] == resolved]
    e.require(elfs and all(r['ELF_class'] == 2 and r['ELF_machine'] == {'amd64': 62, 'arm64': 183}[arch] for r in elfs),
              'actual native ELF identity missing')
    searched=any('RPATH'in line or'RUNPATH'in line for r in elfs for line in r['readelf_metadata'])
    if searched:
        e.require(sqlite_context is not None,'unreviewed final library search path')
        sqlite_runpath(scope,path,expected,sqlite_context,elfs)
    return actual


def payload_permissions(actual, mode, uid, gid):
    original=actual.get('export',{})
    e.require(all(type(value)is int for value in (mode,uid,gid,original.get('mode'),original.get('uid'),original.get('gid')))
              and (original['mode'],original['uid'],original['gid'])==(mode,uid,gid),
              'final original rootfs mode/uid/gid differs from reviewed baseline and installer record')


def source_inputs(family, record, installed, scope, arch, sqlite_loader=None):
    e.require(isinstance(record, dict) and isinstance(installed, dict), 'native build and actual installer records required')
    if family == 'sqlite':
        build = record['build']
        context=(record,installed,sqlite_loader or{})
        expected = json.loads(Path(__file__).with_name('console-sqlite-source-identity.json').read_bytes())
        e.require(all(record[k] == expected[k] for k in ('version', 'source_archive_sha256', 'source_archive_sha3_256', 'source_id'))
                  and build['os'] == 'Linux' and build['architecture'] in ({'amd64': 'x86_64', 'arm64': 'aarch64'}[arch], arch)
                  and build['source_was_not_patched'] is True and build['parser_generated_with_update_limit'] is True
                  and build['actual_source_id'] == record['source_id'] and installed['build'] == build,
                  'reviewed SQLite source/build differs')
        e.require(installed['new_shared_library_sha256'] == build['shared_library_sha256']
                  and installed['new_cli_sha256'] == build['cli_sha256'], 'SQLite installer differs from native outputs')
        e.require(build['actual_version'] == '3.54.1' and build.get('compiler') and build.get('actual_compile_options'), 'SQLite build configuration missing')
        files={row['path']:row for row in scope['complete_rootfs_inventory']}
        manifest=build['payload_files']
        e.require({'bin/sqlite3','lib/libsqlite3.so','lib/libsqlite3.so.0','lib/'+build['library_filename']}<=set(manifest),
                  'complete SQLite payload and lookup aliases required')
        for relative,expected in manifest.items():
            path='usr/local/'+e.relative(relative);actual=files.get(path,{})
            if relative=='share/man/man1/sqlite3.1'and path not in files:
                e.require('symlink'not in expected and e.SHA256.fullmatch(expected.get('sha256',''))
                          and type(expected.get('size'))is int and expected['size']>0 and expected.get('mode')==0o644,
                          'only the reviewed regular SQLite man-page cleanup is permitted')
                continue
            if 'symlink'in expected:
                target=posixpath.normpath(posixpath.join(posixpath.dirname(path),expected['symlink']))
                e.require(actual.get('export',{}).get('kind')=='symlink'and actual['export']['target']==target,'SQLite lookup alias differs')
            else:
                e.require(actual.get('sha256')==expected['sha256']and actual.get('bytes')==expected['size']
                          and actual['export']['mode']==expected['mode']and actual['export']['uid']==actual['export']['gid']==0,
                          'complete SQLite native payload bytes or metadata differ')
        e.require(build['shared_library_size']==files['usr/local/lib/'+build['library_filename']]['bytes']
                  and build['cli_size']==files['usr/local/bin/sqlite3']['bytes'],'SQLite native output size differs')
        for row in installed['repaired_distro_files']:
            e.require(row.get('dpkg_version_metadata_changed') is False and row['package_owner'] in ('libsqlite3-0','sqlite3'),
                      'SQLite dpkg version/owner must remain honest')
            expected = build['shared_library_sha256'] if row['package_owner'] == 'libsqlite3-0' else build['cli_sha256']
            e.require(row['after_sha256'] == expected and e.SHA256.fullmatch(row['before_sha256']), 'SQLite repair transition differs')
            baseline_mode=0o644 if row['package_owner']=='libsqlite3-0'else 0o755
            e.require(row.get('mode')==baseline_mode and row.get('uid',0)==row.get('gid',0)==0,
                      'SQLite installer metadata differs from reviewed distro target')
            payload_permissions(payload(scope,row['path'],expected,arch,context),baseline_mode,0,0)
        library = 'usr/local/lib/' + build['library_filename']
        payload(scope, library, build['shared_library_sha256'], arch,context)
        e.require(any(row['sha256'] == build['shared_library_sha256'] and row['soname'] == ['libsqlite3.so.0']
                      for row in scope['all_ELF_files']), 'actual SQLite SONAME differs')
        for path in ('usr/bin/sqlite3', 'usr/local/bin/sqlite3'):
            payload(scope, path, build['cli_sha256'], arch,context)
        e.require(e.SHA256.fullmatch(build['generated_sqlite3_c_sha256']), 'generated SQLite source hash missing')
        expected = {build['shared_library_sha256'], build['cli_sha256']}
        for row in scope['all_ELF_files']:
            facts = next(r for r in scope['complete_rootfs_inventory'] if r['path'] == row['path'])
            dynamic_consumer='libsqlite3.so.0'in row['needed']and not any(name.startswith('sqlite3_')for name in row.get('defined_symbols',[]))
            if dynamic_consumer:
                if any('RPATH'in line or'RUNPATH'in line for line in row['readelf_metadata']):
                    sqlite_runpath(scope,row['path'],row['sha256'],context,[row])
            if ('libsqlite3.so.0'in row['soname']or 'libsqlite3.so' in Path(row['path']).name or Path(row['path']).name == 'sqlite3'
                    or ('SQLite_provider' in facts.get('feature_ids', [])and not dynamic_consumer)):
                e.require(row['sha256'] in expected, 'extra SQLite ELF provider remains unresolved')
    elif family == 'util':
        source = record['source']
        util_source_condition(source)
        baseline_path = Path(__file__).with_name('console-util-baseline-components.json')
        baseline = {Path(r['path']).name: r for r in json.loads(baseline_path.read_bytes())['components'] if r['architecture'] == arch}
        e.require(source['archive_sha256'] == UTIL_ARCHIVE and source['version'] == '2.41.6'
                  and source['authenticated_signing_fingerprint'] == UTIL_SIGNER
                  and record['architecture'] == arch and installed['build'] == record
                  and record['mount_or_namespace_command_executed'] is False
                  and installed['mount_or_namespace_command_executed'] is False, 'reviewed util source/build differs')
        e.require(record['baseline_sha256'] == e.file_sha(baseline_path) and len(baseline) == 5
                  and record.get('compiler') and all(e.SHA256.fullmatch(record[k]) for k in ('config_h_sha256', 'dpkg_buildflags_sha256')),
                  'util authenticated baseline/build configuration differs')
        log = source['signature_verification_log']
        e.require(e.sha(log.encode()) == source['signature_log_sha256'] and '[GNUPG:] VALIDSIG ' in log
                  and UTIL_SIGNER in log and not any('[GNUPG:] ' + tag in log for tag in ('BADSIG', 'ERRSIG', 'NO_PUBKEY', 'EXPKEYSIG', 'REVKEYSIG')),
                  'strict util source signature proof missing')
        e.require(set(record['artifacts']) == {'libmount.so.1.1.0', 'nsenter', 'unshare'}, 'exact three util outputs required')
        for row in installed['repaired_files']:
            name = Path(row['path']).name
            original = baseline[name]
            e.require(row['before_sha256'] == original['sha256'] and (row['mode'], row['uid'], row['gid'])
                      == (int(original['archive_mode'], 8), original['uid'], original['gid']), 'util original repair target changed')
            actual=payload(scope,row['resolved_path'],record['artifacts'][name]['sha256'],arch)
            payload_permissions(actual,int(original['archive_mode'],8),original['uid'],original['gid'])
        e.require({Path(r['path']).name for r in installed['repaired_files']} == set(record['artifacts']), 'util output census incomplete')
        e.require(record['artifacts']['libmount.so.1.1.0']['soname'] == ['libmount.so.1']
                  and set(record['libmount_before']['features']) <= set(record['libmount_after']['features'])
                  and record['libmount_after']['version'] == '2.41.6', 'libmount ABI/features differ')
        e.require({Path(r['path']).name for r in installed['unchanged_mount_tools']} == {'mount', 'umount'}, 'mount baseline missing')
        for row in installed['unchanged_mount_tools']:
            original = baseline[Path(row['path']).name]
            e.require(row['before_sha256'] == original['sha256'], 'unchanged mount is not the authenticated distro baseline')
            actual = payload(scope, row['resolved_path'], row['before_sha256'], arch)['export']
            e.require((actual['mode'], actual['uid'], actual['gid']) == (row['mode'], row['uid'], row['gid']) == (0o4755, 0, 0),
                      'original mount privileges or ownership changed')
        library = record['artifacts']['libmount.so.1.1.0']
        old_exports = {name + '@' + version for version, name in baseline['libmount.so.1.1.0']['exported_function_versions']}
        new_exports = {s['symbol'] for s in library['symbols'] if s['defined']}
        e.require(old_exports <= new_exports, 'versioned libmount exports removed')
        exports = set()
        for dependency in record['unchanged_runtime_dependencies'].values():
            payload(scope, dependency['path'], dependency['sha256'], arch)
            exports.update(s['symbol'] for s in dependency['symbols'] if s['defined'])
        e.require(all(s['defined'] or s['weak'] or s['symbol'] in exports for artifact in record['artifacts'].values() for s in artifact['symbols']),
                  'strong runtime util symbol/version unresolved')
        for alias in installed['package_library_paths']:
            payload(scope, alias['resolved_path'], record['artifacts']['libmount.so.1.1.0']['sha256'], arch)
        expected = {r['sha256'] for r in record['artifacts'].values()} | {r['before_sha256'] for r in installed['unchanged_mount_tools']}
        for row in scope['all_ELF_files']:
            facts = next(r for r in scope['complete_rootfs_inventory'] if r['path'] == row['path'])
            dynamic_consumer='libmount.so.1'in row['needed']and not any(name.startswith('mnt_')for name in row.get('defined_symbols',[]))
            if dynamic_consumer:e.require(not any('RPATH'in line or'RUNPATH'in line for line in row['readelf_metadata']),'unreviewed libmount consumer loader path')
            if ('libmount.so.1'in row['soname']or('libmount_provider' in facts.get('feature_ids', [])and not dynamic_consumer)
                    or Path(row['path']).name in ('mount', 'umount', 'nsenter', 'unshare')):
                e.require(row['sha256'] in expected, 'extra util ELF provider remains unresolved')
    elif family == 'ncurses':
        lock = json.loads(Path(__file__).with_name('console-ncurses-source-lock.json').read_bytes())
        e.require(record['CVE'] == NCURSES and record['architecture'] == arch and record['source']['lock'] == lock
                  and installed['build'] == record and record['infocmp_main_executed'] is False
                  and record['shared_libraries_or_terminfo_replaced'] is False
                  and installed['shared_libraries_or_terminfo_replaced'] is False, 'reviewed infocmp-only source differs')
        e.require(record['source']['current_upstream_fix_signature_verified'] is True
                  and record['source']['signing_fingerprint'] == lock['upstream_patch']['fingerprint']
                  and record['source']['lock_sha256'] == e.file_sha(Path(__file__).with_name('console-ncurses-source-lock.json'))
                  and record['source']['only_security_functional_source_change'] == 'progs/infocmp.c'
                  and record['source']['base_version_and_RCS_retained'] is True
                  and record['fixed_ELF']['needed'] == record['original_ELF']['needed'], 'infocmp authentication/ABI differs')
        before=record['original'];after=installed['repaired_file']['after']
        e.require(installed['repaired_file']['before']==before and (before['mode'],before['uid'],before['gid'])==(0o755,0,0)
                  and (after['mode'],after['uid'],after['gid'])==(before['mode'],before['uid'],before['gid']),
                  'infocmp before/after metadata differs from reviewed native baseline')
        actual=payload(scope,after['path'],record['fixed_ELF']['sha256'],arch)
        payload_permissions(actual,before['mode'],before['uid'],before['gid'])
        for row in scope['all_ELF_files']:
            facts = next(r for r in scope['complete_rootfs_inventory'] if r['path'] == row['path'])
            library=all(re.fullmatch(r'lib(?:ncursesw?|tinfo)\.so(?:\..*)?',name)for name in row['soname'])and bool(row['soname'])
            if library:continue
            if 'infocmp_provider' in facts.get('feature_ids', []) or Path(row['path']).name == 'infocmp':
                e.require(row['sha256'] == record['fixed_ELF']['sha256'], 'extra infocmp provider remains unresolved')
    elif family=='curl':
        curl_evidence.validate(record,installed,scope,arch)


def component_inputs(scope, native):
    """Check exact collected leads; no marker/name-only absence decision is returned."""
    result = {}
    runtime = native.get('runtime') if native else None
    if runtime is None:
        return {key: 'unknown_missing_native_capture' for key in sorted(CONDITIONS)}
    captures = runtime.get('components', {})
    files = {r['path']: r for r in scope['complete_rootfs_inventory']}
    census = physical_projection(scope)
    for advisory in sorted(CONDITIONS):
        capture = captures.get(advisory, {})
        valid = capture.get('rootfs_census_sha256') == census
        # Every observation must point to actual current bytes. A boolean saying "absent" is insufficient.
        observed = capture.get('provider_files')
        valid = valid and isinstance(observed, dict)
        if valid:
            valid = all(path in files and files[path].get('sha256') == sha for path, sha in observed.items())
        if advisory == 'CVE-2026-78409':
            valid = valid and capture.get('reviewed_source_scope_sha256') == '9c203bc7be0257f2659e7d703c58855bdd1916c3b39f59f47da9340cf56c8ef3'
            valid = valid and bool(observed) and native['build_records'].get('util', {}).get('source', {}).get('archive_sha256') == UTIL_ARCHIVE
        elif advisory == 'CVE-2026-16742':
            # The ordinary libsystemd/shared home1 marker is not a daemon predicate.
            leads = {row['path'] for row in scope.get('systemd_home_candidates_and_activation', [])}
            valid = valid and leads <= set(observed or {})
            valid = valid and capture.get('signed_reference_components_sha256') == scope.get('signed_reference_components_sha256')
            valid = valid and bool(capture.get('all_ELF_source_classifications'))
        elif advisory == 'CVE-2026-9538':
            leads = {row['path'] for row in scope.get('all_perl_Archive_Tar_or_renamed_implementations', [])}
            valid = valid and leads <= set(observed or {}) and bool(capture.get('effective_INC_source'))
            valid = valid and not any(row.get('absolute_locations_not_captured') for row in scope.get('perl_Config_static_include_paths', []))
        elif advisory == 'CVE-2025-47273':
            policy = json.loads(Path(__file__).with_name('console-pip-source-scope.json').read_bytes())
            valid = valid and capture.get('official_pip_wheel_sha256') == policy['official_pip_wheel_sha256']
            valid = valid and all(files.get(path, {}).get('sha256') == sha for path, sha in policy['reviewed_final_metadata_files'].items())
            valid = valid and capture.get('pip_RECORD_inventory_sha256') and capture.get('PackageIndex_source_classifications')
        result[advisory] = 'observations_bound_pending_complete_code_scope_review' if valid else 'unknown_incomplete_component_capture'
    return result


def runtime_inputs(scope, native, arch):
    runtime = native.get('runtime') if native else None
    e.require(isinstance(runtime, dict), 'trusted final native runtime capture required')
    records = native['build_records']
    if 'sqlite' in records:
        build = records['sqlite']['build']
        sqlite = runtime['sqlite']
        required = {'ENABLE_FTS3', 'ENABLE_FTS4', 'ENABLE_FTS5', 'ENABLE_SESSION', 'ENABLE_PREUPDATE_HOOK',
                    'ENABLE_UPDATE_DELETE_LIMIT', 'ENABLE_COLUMN_METADATA', 'ENABLE_LOAD_EXTENSION', 'MAX_VARIABLE_NUMBER=250000'}
        for name in ('global', 'venv'):
            value = sqlite[name]
            e.require(value['source_id'] == records['sqlite']['source_id'] and value['sqlite_version'] == '3.54.1'
                      and required <= set(value['compile_options']) and set(value['compile_options']) == set(build['actual_compile_options']),
                      'final global/venv SQLite code or features differ')
            payload(scope, value['executable'], value['executable_sha256'], arch)
            extension = payload(scope, value['extension_path'], value['extension_sha256'], arch)
            e.require(extension.get('elf_magic') is True, 'final _sqlite3 extension is not actual ELF')
            maps = value['fresh_actual_image_loaded_libraries']
            e.require(maps and value['loader_environment'] == {}, 'normal final SQLite loader environment required')
            for library in maps:
                e.require(library['sha256'] == build['shared_library_sha256'], 'final Python maps old SQLite provider')
                payload(scope, library['path'], library['sha256'], arch,(records['sqlite'],scope['installer_provenance']['sqlite']['value'],value))
            e.require(value['actual_dpkg_status_sha256'] == scope['dpkg_status_sha256'], 'final Python package inventory differs')
            e.require(value['feature_result']['ordinary_SQL_WAL_FTS_session_flags_URI_backup_passed'] is True
                      and value['feature_result']['actual_loaded_library_version_checked'] is True, 'global/venv SQL feature receipt incomplete')
        features = sqlite['feature_result']
        e.require(features['ordinary_SQL_WAL_FTS_session_flags_URI_backup_passed'] is True
                  and features['actual_loaded_library_version_checked'] is True and features['Django_schema_JSON_CRUD_passed'] is True
                  and features['customer_data_or_service_used'] is False, 'final benign SQLite feature receipt incomplete')
        wal = sqlite['legacy_WAL_result']
        e.require(wal['bidirectional_existing_WAL'] is True and wal['native_session_changeset_roundtrip'] is True
                  and wal['synthetic_saved_parameter_preservation'] is True, 'SQLite old-WAL/session compatibility missing')
    if 'util' in records:
        util = runtime['util']
        expected = records['util']['artifacts']['libmount.so.1.1.0']['sha256']
        e.require(util['actual_library'] == records['util']['libmount_after'] and util['loader_environment'] == {}
                  and util['mount_or_namespace_command_executed'] is False, 'final libmount loader/features differ')
        e.require(util['actual_loaded_library_paths'], 'final logical libmount.so.1 resolution missing')
        for row in util['actual_loaded_library_paths']:
            e.require(row['sha256'] == expected, 'final libmount mapped bytes differ')
            payload(scope, row['path'], expected, arch)
    if 'ncurses' in records:
        samples = runtime['ncurses']['normal_infocmp_functional_samples']
        e.require(samples['binary_sha256'] == records['ncurses']['fixed_ELF']['sha256']
                  and e.SHA256.fullmatch(samples['test_source_sha256']) and samples['cases'],
                  'final infocmp benign sample authority missing')
        e.require(all(e.SHA256.fullmatch(row['input_sha256']) and row['actual_sha256'] == row['expected_sha256']
                      and e.SHA256.fullmatch(row['actual_sha256']) for row in samples['cases']), 'final infocmp functional samples differ')
    if 'curl'in records:
        fresh=runtime['curl'];known={r['sha256']for r in records['curl']['payload']if r.get('ELF')}
        e.require(fresh['loader_environment']=={}and fresh['client_library_version'].startswith('libcurl/8.23.0 '), 'final Curl loader condition differs')
        e.require(fresh['CLI']['sha256']in known and fresh['loaded_libraries'],'final Curl code mapping missing')
        payload(scope,fresh['CLI']['path'],fresh['CLI']['sha256'],arch)
        for row in fresh['loaded_libraries']:
            e.require(row['sha256']in known,'final Curl mapped another library')
            payload(scope,row['path'],row['sha256'],arch)
    return True


def known_elf_lineage(scope,native,checks):
    known=set()
    def visit(value,trail=()):
        if isinstance(value,dict):
            if 'sha256'in value and 'path'in value and not any('homed'in str(k)for k in trail):known.add(value['sha256'])
            for key,child in value.items():visit(child,(*trail,key))
        elif isinstance(value,list):
            for child in value:visit(child,trail)
    visit(json.loads(Path(__file__).with_name('console-os-reference-components.json').read_bytes()))
    for family,outputs in native.get('build_outputs',{}).items():
        if checks.get(family)not in(None,'unknown'):known.update(row['sha256']for row in outputs)
    if checks.get('util')not in(None,'unknown'):
        known.update(row['sha256']for row in native['build_records']['util']['unchanged_runtime_dependencies'].values())
    if scope.get('packed_ELF_or_Perl_leads'):return False
    return all(row['sha256']in known for row in scope['all_ELF_files']) and all(
        member.get('sha256')in known for archive in scope['all_shipped_archives_and_packed_payloads']
        for member in archive.get('members',[])if member.get('ELF_magic'))


def pip_subset(scope):
    policy=json.loads(Path(__file__).with_name('console-pip-source-scope.json').read_bytes())
    rows={r['path']:r for r in scope['complete_rootfs_inventory']if r.get('sha256')}
    if not all(rows.get(path,{}).get('sha256')==expected for path,expected in policy['reviewed_final_metadata_files'].items()):return False
    safe=set()
    sites={path.split('/pip/',1)[0]+'/'for path in rows if '/site-packages/pip/'in path}
    if not sites:return False
    for site in sites:
        actual={path[len(site):]:r['sha256']for path,r in rows.items()if path.startswith(site+'pip/')}
        matched=False
        for wheel in policy['official_wheels'].values():
            expected={p:s for p,s in wheel['members'].items()if p.startswith('pip/')}
            expected.update({p[len(site):]:s for p,s in policy['reviewed_final_metadata_files'].items()if p.startswith(site+'pip/')})
            missing=set(expected)-set(actual)
            if (set(actual)<=set(expected)and all(actual[p]==expected[p]for p in actual)
                    and all('tests'in Path(p).parts[:-1]for p in missing)):
                safe.update(actual.values());matched=True;break
        if not matched:return False
    safe.add('57986742d6c3cb547a97775204d4ee31406fb6b43134fc60998c977e94aaefd5')
    if any(r['sha256']not in safe for r in scope['global_static_feature_hits']if'PackageIndex_lead'in r['feature_ids']):return False
    for archive in scope['all_shipped_archives_and_packed_payloads']:
        relevant=any('PackageIndex_lead'in r.get('feature_ids',[])for r in archive.get('members',[]))
        if relevant and archive['sha256']not in policy['official_wheels']:return False
    return True


def component_qualified(advisory,scope,native,checks):
    if advisory=='CVE-2025-47273':return pip_subset(scope)
    if not known_elf_lineage(scope,native,checks):return False
    if advisory=='CVE-2026-16742':
        known=json.loads(Path(__file__).with_name('console-os-reference-components.json').read_bytes())
        allowed=set()
        for package,record in known['systemd'][scope['subject']['architecture']].items():
            if 'homed'not in package:allowed.update(r.get('sha256')for r in record['files'])
        return all(row['sha256']in allowed for row in scope['systemd_home_candidates_and_activation'])
    if advisory=='CVE-2026-9538':
        captured=native['runtime'].get('components',{}).get(advisory,{})
        return (not scope['all_perl_Archive_Tar_or_renamed_implementations']and bool(captured.get('effective_INC_source'))
                and not any(row.get('absolute_locations_not_captured')for row in scope['perl_Config_static_include_paths'])
                and not any(any(key in member.get('feature_ids',[])for key in('Archive_Tar_package','Archive_Tar_reader'))
                            for archive in scope['all_shipped_archives_and_packed_payloads']for member in archive.get('members',[])))
    return False


def inspect_candidate(subject, scope, metadata, raw_reports, native=None):
    validate_scope(scope, subject, metadata)
    findings = [row for raw, sha in raw_reports for row in raw_rows(raw, sha)]
    reasons = []
    if scope.get('collection_complete') is not True or scope.get('collection_errors') or scope.get('unexamined_archive_payloads'):
        reasons.append('incomplete_physical_or_packed_payload_scope')
    packages = scope.get('installed_package_fields', [])
    if not packages or not scope.get('all_dpkg_file_lists_and_md5sums'):
        reasons.append('complete_honest_dpkg_control_inventory_missing')
    if native is None:
        reasons.append('original_native_build_and_final_loader_captures_missing')
    elif native.get('physical') is None:
        reasons.append('original_native_final_rootfs_capture_missing')
    elif physical_projection(native['physical']['scope'])!=physical_projection(scope):
        reasons.append('independent_final_rootfs_capture_differs')
    checks = {}
    for family, ids in [('sqlite', SQLITE), ('util', UTIL | {'CVE-2026-78409'}), ('ncurses', {NCURSES}),('curl',curl_evidence.CVES)]:
        if not any(r['finding'].get('VulnerabilityID') in ids for r in findings):
            continue
        try:
            e.require(native is not None, 'native capture missing')
            outputs = native['build_outputs'][family]
            matches = [r for r in scope['all_ELF_files'] if r['sha256'] in {o['sha256'] for o in outputs}]
            e.require({r['sha256'] for r in matches} == {o['sha256'] for o in outputs}
                      and all(any(r['sha256']==o['sha256'] and r['bytes']==o['size'] for r in matches) for o in outputs),
                      'independent native outputs are not all present in the final image')
            sqlite_loader=native.get('runtime',{}).get('sqlite',{}).get('global')if native.get('runtime')else None
            source_inputs(family, native['build_records'][family], scope['installer_provenance'][family]['value'], scope, subject['architecture'],sqlite_loader)
            checks[family] = 'source_outputs_matched'
        except (ValueError, KeyError, TypeError):
            checks[family] = 'unknown'
            reasons.append(family + '_source_or_physical_output_incomplete')
    acl_status={'status':'unknown_missing_exact_ACL_capture','old_kernel_profile':'separate_target_result_required'}
    if any(r['finding'].get('VulnerabilityID')==acl_evidence.CVE for r in findings):
        try:
            acl_evidence.original_collection(scope,native['physical']['scope'])
            acl_status=acl_evidence.qualify(scope,native,subject['architecture'])
            checks['acl']='source_outputs_matched'
        except (ValueError,KeyError,TypeError,AttributeError):
            checks['acl']='unknown';reasons.append('ACL_source_physical_caller_or_fresh_ordinary_capture_incomplete')
    # Component observations are collected, not converted into absence from a marker or two paths.
    component_notes=[]
    if any(r['finding'].get('VulnerabilityID') in CONDITIONS for r in findings):
        if scope.get('all_perl_Archive_Tar_or_renamed_implementations'):
            component_notes.append('Archive_Tar_provider_requires_exact_source_classification')
        if scope.get('systemd_home_candidates_and_activation'):
            component_notes.append('systemd_component_or_activation_requires_exact_source_classification')
        if scope.get('packed_ELF_or_Perl_leads'):
            reasons.append('packed_provider_requires_complete_classification')
    if native is not None and native.get('runtime') is None:
        reasons.append('final_global_venv_loader_ABI_and_component_capture_missing')
    runtime_status = 'unknown'
    try:
        runtime_inputs(scope, native, subject['architecture'])
        runtime_status = 'native_loader_and_benign_results_bound'
    except (ValueError, KeyError, TypeError, AttributeError):
        reasons.append('final_native_runtime_inputs_incomplete')
    decisions=[]
    packages={row['Package']:row for row in scope.get('installed_package_fields',[])}
    complete=not reasons and runtime_status!='unknown'
    for row in findings:
        finding=row['finding'];advisory=finding.get('VulnerabilityID');package=packages.get(finding.get('PkgName'),{})
        source=(package.get('Source')or package.get('Package','')).split(' ',1)[0]
        family='sqlite'if advisory in SQLITE else'util'if advisory in UTIL|{'CVE-2026-78409'}else'ncurses'if advisory==NCURSES else'curl'if advisory in curl_evidence.CVES else'acl'if advisory==acl_evidence.CVE else None
        expected_source={'sqlite':'sqlite3','util':'util-linux','ncurses':'ncurses','curl':'curl','acl':'acl'}.get(family)
        matches=(complete and family is not None and checks.get(family)!='unknown'
                 and row['class']=='os-pkgs'and row['type']=='debian'and source==expected_source
                 and finding.get('Severity')in('HIGH','CRITICAL')
                 and package.get('Status')=='install ok installed'and package.get('Architecture')in(subject['architecture'],'all')
                 and package.get('Version')==finding.get('InstalledVersion')
                 and finding.get('SrcName',source)==source
                 and (family!='acl'or finding.get('PkgName')=='libacl1'))
        disposition='unknown'
        if matches:
            if advisory=='CVE-2026-78409':
                try:
                    util_source_condition(native['build_records']['util']['source'],native['source_files']['util'],require_branch=True)
                    disposition='not_affected'
                except (ValueError,KeyError,TypeError):pass
            else:disposition='source_fixed'
        if (complete and advisory in CONDITIONS-{'CVE-2026-78409'}and native is not None and finding.get('Severity')in('HIGH','CRITICAL')
                and component_qualified(advisory,scope,native,checks)):
            if advisory=='CVE-2025-47273':
                location=str(finding.get('PkgPath')or row['target']or'')
                if (row['class']=='lang-pkgs'and row['type']in('python-pkg','python','cyclonedx')and finding.get('PkgName')=='setuptools'
                        and('pip/'in location or'pip-'in location)):disposition='not_affected'
            elif (row['class']=='os-pkgs'and row['type']=='debian'and source in({'systemd'}if advisory=='CVE-2026-16742'else{'perl'})
                  and package.get('Version')==finding.get('InstalledVersion')):
                disposition='not_affected'
        decision={**row,'decision':disposition}
        if advisory=='CVE-2026-78409'and disposition=='not_affected':
            decision.update(justification='vulnerable_code_not_present',source_condition_sha256=e.file_sha(Path(__file__).with_name('console-util-78409-source-condition.json')))
        if advisory==acl_evidence.CVE and disposition=='source_fixed':
            decision.update(justification='reviewed_fixed_provider_and_source_bound_callers',
                            source_condition_sha256=acl_status['source_condition_sha256'],
                            old_kernel_profile='separate_target_result_required')
        decisions.append(decision)
    qualified=bool(decisions)and all(row['decision']!='unknown'for row in decisions)
    return {'kind': 'rainbond-console-security-inputs', 'schema_version': 1, 'subject': image_binding(subject),
            'status': 'qualified'if qualified else'unknown', 'final_disposition':None,
            'raw_rows': findings,'decisions':decisions,'source_checks': checks,
            'runtime_checks': runtime_status,
            'component_checks': component_inputs(scope, native),
            'missing_or_unreviewed': sorted(set(reasons+component_notes)),
            'ACL_status': acl_status['status'] if checks.get('acl')=='source_outputs_matched' else 'conditional_unknown_consumers',
            'ACL_checks':acl_status,
            'raw_findings_modified': False, 'candidate_code_executed_by_scanner': False}


def remaining_problems(raw, raw_sha, remaining, assessment):
    """Clear only a coarse issue whose every exact original raw occurrence qualifies."""
    choices={(row['raw_sha256'],row['pointer']):row['decision']for row in assessment['decisions']}
    rows=[]
    for number,target in enumerate(raw.get('Results',[])):
        for index,finding in enumerate(target.get('Vulnerabilities')or[]):
            problem={'target':target.get('Target'),'package':finding.get('PkgName'),'version':finding.get('InstalledVersion'),
                     'advisory':finding.get('VulnerabilityID'),'severity':finding.get('Severity')}
            rows.append((problem,(raw_sha,f'/Results/{number}/Vulnerabilities/{index}')))
    result=[]
    for problem in remaining:
        matches=[key for value,key in rows if value==problem]
        if not(matches and all(choices.get(key)in('source_fixed','not_affected')for key in matches)):
            result.append(problem)
    return result
