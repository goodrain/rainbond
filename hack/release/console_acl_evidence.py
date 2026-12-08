"""Exact reviewed ACL source/output/caller joins; unknown callers stay blocked."""
import json
from pathlib import Path, PurePosixPath
import re
import struct

import platform_scan_evidence as e

HERE=Path(__file__).resolve().parent
CVE='CVE-2026-54369'
DATA=('acl-config.h','acl-dpkg-buildflags.txt','acl-source-signature.log','cp-config.h','cp-dpkg-buildflags.txt','tar-config.h','tar-dpkg-buildflags.txt')
OUTPUTS=('libacl/libacl.so.1.2.2400','tar','cp')
COMMANDS=['tar','tar','cp','cp','cp','sed','install','mv','mv']
LEAD_FEATURES={'libacl_literal','ACL_legacy_get_file','ACL_legacy_set_file','ACL_legacy_get_fd','ACL_legacy_set_fd'}


def condition():return json.loads((HERE/'console-acl-source-condition.json').read_bytes())


def normal_receipt(value,installation_sha,provider,provider_sha):
    e.require(value.get('schema')==1 and value.get('installation_receipt_sha256')==installation_sha
              and value.get('loaded_library_path')==provider and value.get('loaded_library_sha256')==provider_sha,
              'fresh ordinary ACL receipt belongs to another installation/provider')
    e.require(value.get('checks')==[{'command':name,'arguments_are_fixed_scratch_fixtures':True}for name in COMMANDS]
              and all(value.get(k)is True for k in ('cp_existing_directory_owner_update_fixture_checked',
                  'shadow_normal_file_directory_and_FIFO_FD_interfaces','ordinary_native_functionality_checked',
                  'old_target_profile_acceptance_is_separate'))and bool(value.get('kernel'))
              and value.get('whole_image_CVE_or_absence_disposition')is False,'original ordinary ACL cases incomplete')


def api(name):return name.startswith('acl_')or name.split('@',1)[0]in ('perm_copy_fd','perm_copy_file')
def library(name):return name=='libacl.so'or name.startswith('libacl.so.')


def aux_cache_data(body):
    """Parse the glibc2.41 auxiliary cache header, entries and SONAME table."""
    if not body.startswith(b'glibc-ld.so.auxcache-2.0')or len(body)<32:return False
    count,length=struct.unpack_from('<II',body,24);offset=32+48*count
    if len(body)!=offset+length or not length:return False
    table=body[offset:];starts=set();cursor=0
    while cursor<len(table):
        end=table.find(b'\0',cursor)
        if end<0 or cursor and not re.fullmatch(rb'[A-Za-z0-9_.+@-]+',table[cursor:end]):return False
        starts.add(cursor);cursor=end+1
    if table[:1]!=b'\0':return False
    used={0}
    for number in range(count):
        soname=struct.unpack_from('<I',body,32+48*number+36)[0]
        if soname not in starts:return False
        used.add(soname)
    return used==starts


def closed_graph(rows,aliases,provider,expected):
    files={'/'+r['resolved_path'].lstrip('/'):r for r in rows}
    links={'/'+r['alias'].lstrip('/'):'/'+r['canonical'].lstrip('/')for r in aliases}
    providers={name for name,row in files.items()if library(PurePosixPath(name).name)
               or any(library(PurePosixPath(n).name)for n in row.get('soname',[]))
               or any(api(n)for n in row.get('defined_symbols',[]))}
    for name,target in links.items():
        if library(PurePosixPath(name).name):
            e.require(target in files,'unresolved physical ACL alias');providers.add(target)
    e.require(providers=={provider},'unknown/missing physical ACL provider')
    names={}
    for name,row in files.items():
        for spelling in [PurePosixPath(name).name,*row.get('soname',[])]:names.setdefault(spelling,set()).add(name)
    for name,target in links.items():
        if target in files:names.setdefault(PurePosixPath(name).name,set()).add(target)
    consumers=[]
    for name,row in files.items():
        uses=any(api(n)for n in row.get('ACL_interface_symbols',[]))
        for dependency in row.get('needed',[]):
            expanded=re.sub(r'\$\{ORIGIN\}|\$ORIGIN(?=/|$)',str(PurePosixPath(name).parent),dependency)
            basename=PurePosixPath(expanded).name
            if expanded.startswith('/')and'$'not in expanded:
                target=links.get(expanded,expanded);candidates={target}if target in files else set()
            elif '/'not in expanded and'$'not in expanded:candidates=names.get(expanded,set())
            else:
                e.require(not library(basename)and not(names.get(basename,set())&providers),'unresolved relative/tokenized ACL dependency')
                candidates=set()
            if library(basename)or candidates&providers:
                e.require(candidates=={provider},'ambiguous ACL dependency binding');uses=True
        if uses:consumers.append(name)
    e.require(sorted(consumers)==sorted(expected),'unknown/missing physical ACL consumer')
    return links


def build_capture(exports,arch):
    exports=Path(exports);raw=(exports/'static-build-record.json').read_bytes();source=(exports/'source-provenance.json').read_bytes()
    value={'record':json.loads(raw),'record_raw_json':raw.decode(),'record_sha256':e.sha(raw),
           'source_raw_json':source.decode(),'source_sha256':e.sha(source),'data_files':{name:(exports/name).read_text()for name in DATA}}
    source_condition(value,arch)
    record=value['record'];actual=set()
    for path in exports.rglob('*'):
        if path.is_dir()and not path.is_symlink():continue
        name=str(path.relative_to(exports));actual.add(name)
        if name=='static-build-record.json':continue
        row=record['files'][name]
        if 'link'in row:e.require(path.is_symlink()and path.readlink().as_posix()==row['link'],'ACL output link differs')
        else:e.require(not path.is_symlink()and e.file_sha(path)==row['sha256']and path.stat().st_size==row['size']
                       and path.stat().st_mode&0o7777==row['mode'],'actual ACL build output differs')
    e.require(actual==set(record['files'])|{'static-build-record.json'},'unexpected/missing ACL build output')
    return value


def source_condition(capture,arch):
    policy=condition();record=capture['record'];source_raw=capture['source_raw_json'].encode();source=json.loads(source_raw)
    raw=capture['record_raw_json'].encode()
    e.require(e.sha(raw)==capture['record_sha256']and json.loads(raw)==record,'original raw ACL record differs')
    e.require(record.get('schema')==1 and record.get('architecture')==arch
              and record.get('actual_libacl_files')==[OUTPUTS[0]]
              and record.get('candidate_main_or_library_executed_by_recorder')is False
              and record.get('native_functional_validation_pending')is True
              and record.get('runtime_installation_pending_full_physical_scope')is True
              and record.get('dpkg_versions_rewritten')is False,'original ACL build schema/flags differ')
    expected=set(DATA)|set(OUTPUTS)|{'source-provenance.json','libacl/libacl.so','libacl/libacl.so.1'}
    e.require(set(record['files'])==expected,'exact thirteen ACL output entries required')
    e.require(capture['source_sha256']==e.sha(source_raw)==record['files']['source-provenance.json']['sha256']
              and len(source_raw)==record['files']['source-provenance.json']['size'],'independent ACL source bytes differ')
    e.require(source.get('lock')==policy['lock']and source.get('lock_sha256')==policy['lock_sha256']
              and source.get('ACL_current_signature_verified')is True and source.get('candidate_built_or_executed')is False,
              'exact authenticated ACL/GNU source tuple required')
    inventory=source['source_files'];runtime=policy['policy']
    e.require(len(inventory)==runtime['prepared_source_file_count']and e.sha(e.canonical(inventory))==runtime['prepared_source_files_sha256'],
              'reviewed patched C source inventory differs')
    for name in DATA:
        body=capture['data_files'][name].encode();row=record['files'][name]
        e.require(e.sha(body)==row['sha256']and len(body)==row['size']and row['mode']==0o644,'ACL actual config/flags/signature bytes differ')
    signature=capture['data_files']['acl-source-signature.log'];fingerprint=policy['lock']['acl_signing_fingerprint']
    statuses=[s.split()for s in signature.splitlines()if s.startswith('[GNUPG:] ')]
    e.require(any(len(s)>1 and s[1]=='GOODSIG'for s in statuses)
              and any(len(s)>3 and s[1]=='VALIDSIG'and s[2]==fingerprint and s[-1]==fingerprint for s in statuses)
              and not any(len(s)>1 and s[1]in {'EXPKEYSIG','REVKEYSIG','BADSIG','ERRSIG','KEYEXPIRED','SIGEXPIRED','KEYREVOKED','NO_PUBKEY'}for s in statuses),
              'strict current ACL source signature receipt missing')
    for config,macros in [('tar-config.h',['HAVE_POSIX_ACLS','USE_ACL','HAVE_ACL_LIBACL_H']),('cp-config.h',['USE_ACL','USE_XATTR','HAVE_ACL_SET_FD'])]:
        for macro in macros:
            suffix=r'(?:[ \t]+1|[ \t]+/\*\*/|[ \t]*)[ \t]*$'if macro=='HAVE_POSIX_ACLS'else r' 1$'
            e.require(re.search('^#define '+macro+suffix,capture['data_files'][config],re.M),'actual reviewed ACL feature configuration missing')
    for name in ('libacl/libacl.so','libacl/libacl.so.1'):e.require(record['files'][name]=={'link':'libacl.so.1.2.2400'},'installed-form ACL aliases differ')
    return source


def classify_leads(root,scope):
    """Classify bytes already in the full census; never skip a path or a carrier."""
    root=Path(root);rows={r['path']:r for r in scope['complete_rootfs_inventory']};result=[]
    allowed=condition()['policy']['architectures'][scope['subject']['architecture']]['files']
    for lead in scope['libacl_consumer_scope']['literal_or_dlopen_leads']:
        name=lead['path'];row=rows[name];path=root/name;kind='unknown'
        if row.get('elf_magic')and '/'+row['resolved_path']in allowed:kind='ELF_checked_by_closed_graph'
        elif name in ('usr/local/share/rainbond-acl/actual-code-provenance.json','usr/local/share/rainbond-acl/normal-functional-checks.json'):
            value=json.loads(path.read_bytes())
            if value.get('schema')==1 and (value.get('static_installation_verified')is True or value.get('ordinary_native_functionality_checked')is True):kind='ACL_receipt_data'
        elif name=='var/lib/dpkg/status'and e.file_sha(path)==scope['dpkg_status_sha256']:kind='parsed_dpkg_status_data'
        elif any(v['path']==name for v in scope['all_dpkg_file_lists_and_md5sums']):kind='parsed_dpkg_list_or_md5_data'
        elif name=='var/cache/ldconfig/aux-cache'and aux_cache_data(path.read_bytes()):kind='parsed_ldconfig_auxiliary_cache_data'
        elif name=='var/lib/dpkg/info/libacl1:'+scope['subject']['architecture']+'.symbols':
            expected=condition()['data_metadata']['libacl1_symbols_sha256']
            if row['sha256']==expected and e.file_sha(path)==expected:kind='exact_published_dpkg_symbols_data'
        elif name=='etc/ld.so.cache'and path.read_bytes().startswith(b'glibc-ld.so.cache'):kind='loader_cache_data_with_closed_provider_graph'
        result.append({'path':name,'sha256':row['sha256'],'classification':kind})
    return result


def unique_rows(rows,label,key='path'):
    e.require(isinstance(rows,list),'missing '+label+' collection')
    result={}
    for row in rows:
        e.require(isinstance(row,dict)and isinstance(row.get(key),str)
                  and row[key]not in result,'duplicate/invalid '+label+' coordinate')
        result[row[key]]=row
    return result


def collection_projection(scope):
    """Close every derived ACL collection against the complete physical census."""
    import platform_console_scope as collector
    e.require(scope.get('collection_complete')is True and not scope.get('collection_errors')
              and not scope.get('unexamined_archive_payloads'),'incomplete ACL physical/packed collection')
    rows=unique_rows(scope['complete_rootfs_inventory'],'rootfs')
    payloads={name:row for name,row in rows.items()if row['export']['kind']in ('file','hardlink')}
    features={}
    for name,row in payloads.items():
        values=row.get('feature_ids')
        e.require(isinstance(values,list)and all(isinstance(v,str)for v in values)
                  and len(values)==len(set(values))and 'carrier_magic'in row
                  and type(row.get('elf_magic'))is bool,'missing original ACL per-file facts')
        if values:features[name]={'path':name,'sha256':row['sha256'],'feature_ids':values}
    observed=unique_rows(scope['global_static_feature_hits'],'global feature')
    e.require(observed==features,'complete original per-file feature collection differs')
    expected={name:row for name,row in features.items()if set(row['feature_ids'])&LEAD_FEATURES}
    leads=unique_rows(scope['libacl_consumer_scope']['literal_or_dlopen_leads'],'ACL lead')
    e.require(leads==expected,'complete original ACL literal/dlopen lead collection differs')
    classified=unique_rows(scope['ACL_lead_classifications'],'ACL classification')
    e.require(set(classified)==set(expected),'complete ACL classification collection differs')
    arch=scope['subject']['architecture'];policy=condition();allowed=policy['policy']['architectures'][arch]['files']
    info=unique_rows(scope['all_dpkg_file_lists_and_md5sums'],'dpkg metadata')
    receipt_paths={'usr/local/share/rainbond-acl/actual-code-provenance.json',
                   'usr/local/share/rainbond-acl/normal-functional-checks.json'}
    for name,lead in classified.items():
        row=rows[name];kind='unknown'
        if row.get('elf_magic')and '/'+row['resolved_path']in allowed:kind='ELF_checked_by_closed_graph'
        elif not row.get('elf_magic'):
            if name in receipt_paths:kind='ACL_receipt_data'
            elif name=='var/lib/dpkg/status'and row['sha256']==scope['dpkg_status_sha256']:kind='parsed_dpkg_status_data'
            elif name in info and info[name]['sha256']==row['sha256']:kind='parsed_dpkg_list_or_md5_data'
            elif name=='var/cache/ldconfig/aux-cache':kind='parsed_ldconfig_auxiliary_cache_data'
            elif name=='var/lib/dpkg/info/libacl1:'+arch+'.symbols'and row['sha256']==policy['data_metadata']['libacl1_symbols_sha256']:kind='exact_published_dpkg_symbols_data'
            elif name=='etc/ld.so.cache':kind='loader_cache_data_with_closed_provider_graph'
        e.require(kind!='unknown'and lead=={'path':name,'sha256':row['sha256'],'classification':kind},
                  'unreviewed or mismatched ACL lead classification')
    expected_carriers={name:row['sha256']for name,row in payloads.items()
                       if row['carrier_magic']or collector.ARCHIVE_SUFFIX.search(PurePosixPath(name).name)}
    carriers=unique_rows(scope['all_shipped_archives_and_packed_payloads'],'packed carrier')
    e.require({name:row['sha256']for name,row in carriers.items()}==expected_carriers,
              'complete original packed carrier collection differs')
    packed=[]
    for name,carrier in sorted(carriers.items()):
        members=unique_rows(carrier['members'],'packed member')
        e.require(type(carrier.get('member_count'))is int and carrier['member_count']==len(members)
                  and not carrier.get('errors_or_unexamined')and carrier.get('candidate_code_executed')is False,
                  'incomplete or inconsistent packed member collection')
        for coordinate,member in members.items():
            e.require(coordinate.startswith(PurePosixPath(name).name+'!')and not member.get('body_inspection'),
                      'unexamined or invalid packed member coordinate')
            if member['kind']not in ('link','directory'):
                e.require(e.SHA256.fullmatch(member.get('sha256',''))and type(member.get('ELF_magic'))is bool
                          and isinstance(member.get('feature_ids'),list),'missing packed member body facts')
        packed.append({**carrier,'members':[members[key]for key in sorted(members)]})
    elves=unique_rows(scope['all_ELF_files'],'ELF')
    e.require(set(elves)=={name for name,row in payloads.items()if row['elf_magic']}
              and type(scope.get('all_ELF_count'))is int and len(elves)==scope['all_ELF_count'],
              'complete ACL ELF collection differs')
    aliases=unique_rows(scope['ELF_logical_aliases'],'ELF alias','alias')
    # The original native collector independently parses these same bytes. Keep
    # parsed symbols/dependencies and all carrier bodies in that join, so a
    # scanner-side edit cannot hide a caller or erase/relabel a packed member.
    return e.sha(e.canonical({'features':[features[key]for key in sorted(features)],
                             'classifications':[classified[key]for key in sorted(classified)],
                             'ELF':[elves[key]for key in sorted(elves)],
                             'aliases':[aliases[key]for key in sorted(aliases)],'carriers':packed,
                             'carrier_sources':[{'path':name,'sha256':payloads[name]['sha256'],
                                                 'carrier_magic':payloads[name]['carrier_magic']}
                                                for name in sorted(expected_carriers)]}))


def original_collection(scope,original):
    e.require(collection_projection(scope)==collection_projection(original),
              'independent original ACL collection differs')


def qualify(scope,native,arch):
    collection_projection(scope)
    policy=condition();rules=policy['policy']['architectures'][arch];capture=native['acl_capture']
    source=source_condition(capture,arch);record=capture['record'];installed=scope['installer_provenance']['acl'];receipt=installed['value']
    e.require(receipt.get('schema')==1 and receipt.get('architecture')==arch and receipt.get('source')==source
              and receipt.get('source_lock_sha256')==policy['lock_sha256']and receipt.get('runtime_policy_sha256')==policy['policy_sha256']
              and receipt.get('static_build_record_sha256')==capture['record_sha256']
              and receipt.get('static_installation_verified')is True and receipt.get('normal_functionality_pending')is True
              and receipt.get('kernel_old_profile_validation_pending')is True and receipt.get('final_image_CVE_or_absence_disposition')is False,
              'ACL installer is not bound to original independent source/build bytes')
    e.require(receipt['actual_consumer_paths']==rules['consumer_paths']and receipt['replaced_paths']==rules['replacement_paths'],
              'ACL installer scope differs')
    before={name:{k:row[k]for k in ('sha256','size','mode','uid','gid')}for name,row in rules['files'].items()}
    e.require(receipt['before_files']==before,'ACL original file/source binding differs')
    rows={r['path']:r for r in scope['complete_rootfs_inventory']};after=receipt['after_files']
    outputs={r['path']:r for r in native['build_outputs']['acl']};expected_outputs={}
    for component,path in rules['replacement_paths'].items():expected_outputs[path]=record['files'][{'libacl':OUTPUTS[0],'tar':'tar','cp':'cp'}[component]]
    e.require(set(after)==set(before)and set(outputs)==set(OUTPUTS),'exact ACL original/final output set required')
    for name,old in before.items():
        state=after[name];physical=rows[name.lstrip('/')];export=physical['export']
        e.require(all(state[k]==old[k]for k in ('mode','uid','gid'))and all(export[k]==state[k]for k in ('mode','uid','gid'))
                  and physical['sha256']==state['sha256']and physical['bytes']==state['size'],'ACL final original tar bytes/mode/owner differ')
        if name in expected_outputs:
            expected=expected_outputs[name];e.require(state['sha256']==expected['sha256']and state['size']==expected['size'],'installed ACL bytes differ from build')
        else:e.require(state==old,'retained exact ACL caller changed')
    for name,actual in outputs.items():e.require(all(actual[k]==record['files'][name][k]for k in ('sha256','size')),'independent original ACL payload differs')
    links=closed_graph(scope['all_ELF_files'],scope['ELF_logical_aliases'],rules['library_path'],rules['consumer_paths'])
    e.require({name:target for name,target in links.items()if target in rules['files']}==receipt['aliases'],'all actual ACL aliases differ')
    e.require(all(links.get(name)==target for name,target in rules['expected_reference_aliases'].items()),'reviewed ACL alias missing')
    for name,state in receipt['alias_link_metadata'].items():
        export=rows[name.lstrip('/')]['export'];e.require(all(export[k]==state[k]for k in ('mode','uid','gid')),'ACL alias original attributes differ')
        target=state['target'];normalized=str(PurePosixPath(target))if target.startswith('/')else str(PurePosixPath(name).parent/target)
        e.require(export['target']==__import__('posixpath').normpath(normalized).lstrip('/'),'ACL alias original target differs')
    packages={r['Package']:r for r in scope['installed_package_fields']}
    for name,expected in policy['policy']['packages'].items():
        package=packages[name];source_field=package.get('Source')or name;match=re.fullmatch(r'([^ ()]+)(?: \(([^()]+)\))?',source_field)
        e.require(match and package['Version']==expected['version']and match[1]==expected['source']
                  and(match[2]or package['Version'])==expected['source_version']and package['Status']=='install ok installed',
                  'honest exact ACL caller package/source tuple changed')
    e.require(receipt['package_metadata_unchanged']['status_sha256']==scope['dpkg_status_sha256'],'original dpkg status differs')
    symbols={r['resolved_path']:r for r in scope['all_ELF_files']}
    provider=symbols[rules['library_path'].lstrip('/')]
    for name,version in policy['lock']['baseline_acl_export_versions'].items():
        e.require(name+'@@'+version in provider['defined_symbols'],'original ACL versioned export missing')
    for name in ('acl_get_file_at','acl_set_file_at','acl_extended_file_at','acl_delete_def_file_at'):
        e.require(name+'@@ACL_1.3'in provider['defined_symbols'],'fixed ACL_1.3 export missing')
    for name in ('acl_get_file_at','acl_set_file_at','acl_delete_def_file_at'):
        e.require(name+'@ACL_1.3'in symbols['usr/bin/tar']['undefined_symbols'],'tar did not adopt reviewed fixed interfaces')
    for name in ('usr/sbin/useradd','usr/sbin/usermod'):e.require('perm_copy_fd@ACL_1.1'in symbols[name]['undefined_symbols'],'exact shadow FD consumer missing')
    leads=scope.get('ACL_lead_classifications',[]);expected={r['path']:r['sha256']for r in scope['libacl_consumer_scope']['literal_or_dlopen_leads']}
    e.require({r['path']:r['sha256']for r in leads}==expected and all(r['classification']!='unknown'for r in leads),'unclassified ACL literal/dlopen code lead')
    for archive in scope['all_shipped_archives_and_packed_payloads']:
        e.require(not any(any(feature.startswith('ACL_')or feature=='libacl_literal'for feature in member.get('feature_ids',[]))or member.get('ELF_magic')for member in archive['members']),
                  'packed ACL or ELF payload requires exact source classification')
    fresh=native['runtime']['acl'];raw=fresh['raw_json'].encode()
    e.require(e.sha(raw)==fresh['sha256']and json.loads(raw)==fresh['value']
              and fresh['checker_sha256']==json.loads((HERE/'console-os-source-helpers.json').read_bytes())['acl']['build/acl-security/check_normal.py']
              and fresh['context']=={'cap_drop':['ALL'],'cap_add':['CHOWN'],'network':'none','read_only':True,'no_new_privileges':True,'user':'0:0','seccomp':'runtime-default'},
              'fresh ordinary ACL original checker/context differs')
    selected=fresh['selected_native'];selected_raw=fresh['selected_raw_json'].encode()
    helpers=json.loads((HERE/'console-os-source-helpers.json').read_bytes())['acl']
    e.require(e.sha(selected_raw)==fresh['selected_sha256']and json.loads(selected_raw)==selected
              and selected['installation_receipt_sha256']==installed['sha256']and selected['architecture']==arch
              and selected['runtime_policy_sha256']==policy['policy_sha256']
              and selected['collector_source_sha256']==e.file_sha(HERE/'console-security-probes/acl_selected.py')
              and selected['parser_sources']=={name:helpers['build/acl-security/'+name]for name in ('install_fixed.py','elf_identity.py')}
              and selected['actual_files']==after and selected['attributes']==receipt['original_attributes_unchanged']
              and selected['aliases']==receipt['aliases']and selected['alias_link_metadata']==receipt['alias_link_metadata']
              and selected['application_or_ACL_candidate_executed_by_collector']is False,
              'original selected ACL attributes/symbols/package metadata capture differs')
    e.require(set(selected['actual_provider_and_consumer_symbols'])==set(rules['files'])
              and all(info['machine']==rules['machine']and info['search_path']is False
                      for info in selected['actual_provider_and_consumer_symbols'].values()),
              'reviewed ACL native architecture or loader search path differs')
    normal_receipt(fresh['value'],installed['sha256'],rules['library_path'],after[rules['library_path']]['sha256'])
    return {'status':'exact_source_outputs_consumers_and_fresh_ordinary_checks_bound','CVE':CVE,
            'source_condition_sha256':e.file_sha(HERE/'console-acl-source-condition.json'),'old_kernel_profile':'separate_target_result_required'}
