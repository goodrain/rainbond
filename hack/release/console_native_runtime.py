"""Original-job benign Console checks and static export; no shared environment."""
import json
import os
from pathlib import Path
import re
import select
import subprocess

import platform_scan_evidence as e
import platform_console_security as console
from console_native_export import PROBES, docker_env


def invoke(image, executable, argv, mounts, command, *, cap_add=(), env=None):
    args = ['docker','run','--rm','--network','none','--read-only','--cap-drop','ALL',
            '--user','0:0','--security-opt','no-new-privileges','--tmpfs','/tmp:rw,nosuid,nodev','-e','PYTHONDONTWRITEBYTECODE=1']
    for name in cap_add:
        e.require(name=='CHOWN','only the ordinary scratch owner fixture may add CHOWN');args += ['--cap-add',name]
    for name,value in (env or {}).items():
        e.require(name=='ARCHITECTURE'and value in ('amd64','arm64'),'unreviewed native metadata environment');args += ['--env',name+'='+value]
    for source, target, readonly in mounts:
        args += ['--mount','type=bind,src='+str(source)+',dst='+target+(',readonly' if readonly else '')]
    return command([*args,'--entrypoint',executable,image,*argv])


def wal_check(image, old, work, command, session_passed):
    work.mkdir(mode=0o700)
    work.chmod(0o777)  # Synthetic mount only, under the exclusive 0700 job workspace; keep image's normal UID.
    command(['docker','pull',old],capture=False)
    name = 'console-wal-' + os.environ['GITHUB_RUN_ID'] + '-' + work.parent.name[-12:]
    args = ['docker','run','--rm','-i','--name',name,'--network','none','--read-only','--cap-drop','ALL',
            '--security-opt','no-new-privileges','--tmpfs','/tmp:rw,nosuid,nodev','--mount','type=bind,src='+str(work)+',dst=/synthetic',
            '--entrypoint','/usr/local/bin/python',old,'-u','-c',(PROBES/'old_wal.py').read_text(),'/synthetic/existing.sqlite']
    process = subprocess.Popen(args,env=docker_env(),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    def line():
        e.require(select.select([process.stdout],[],[],60)[0], 'legacy WAL protocol timed out')
        return json.loads(process.stdout.readline())
    try:
        before = line()
        e.require(before == {'version':'3.46.1','ready':True} and (work/'existing.sqlite-wal').is_file(), 'actual old SQLite WAL was not produced')
        new = json.loads(invoke(image,'/usr/local/bin/python',['-c',(PROBES/'new_wal.py').read_text(),'/synthetic/existing.sqlite'],[(work,'/synthetic',False)],command))
        process.stdin.write('\n');process.stdin.flush();observed = line()
        e.require(new['version']=='3.54.1' and new['old_saved_parameters_preserved'] is True
                  and observed == [[1,'18.20.8','preserved'],[2,'24.23.0','new-synthetic-row']]
                  and process.wait(timeout=20)==0 and session_passed, 'actual SQLite/session/old-WAL roundtrip failed')
        return {'old_version':before['version'],'new_version':new['version'],'bidirectional_existing_WAL':True,
                'native_session_changeset_roundtrip':session_passed,'synthetic_saved_parameter_preservation':True,
                'DB_or_customer_files_exported':False}
    finally:
        subprocess.run(['docker','rm','-f',name],env=docker_env(),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)
        if process.poll() is None: process.kill();process.wait(timeout=20)


def collect(image, config, root, exports, work, records, arch, command):
    mounts = [(PROBES,'/proof',True),(exports/'probes','/native-probes',True)]
    sqlite = {}
    for key, executable in [('global','/usr/local/bin/python'),('venv','/app/ui/py_venv/bin/python')]:
        sqlite[key] = json.loads(invoke(image,executable,['/proof/python_identity.py'],mounts,command))
        samples = work/('sqlite-'+key);samples.mkdir(mode=0o700)
        samples.chmod(0o777)
        args = ['/proof/sqlite_features.py','/synthetic'] + (['sql-only'] if key=='global' else [])
        invoke(image,executable,args,[*mounts,(samples,'/synthetic',False)],command)
        result = json.loads((samples/'probe-result.json').read_bytes())
        e.require(result['ordinary_SQL_WAL_FTS_session_flags_URI_backup_passed'] is True, 'actual SQLite benign features failed')
        sqlite[key]['feature_result'] = result
    sqlite['feature_result'] = sqlite['venv']['feature_result']
    session = invoke(image,'/native-probes/sqlite-session',[],mounts,command).decode()
    session_passed = session.strip()=='Session/preupdate normal changeset creation and apply passed'
    e.require(session_passed, 'actual native session changeset probe failed')
    body = (root/'Dockerfile').read_text()
    old = re.search(r'(?m)^ARG PYTHON_SLIM_BASE=(\S+@sha256:[a-f0-9]{64})$',body)
    e.require(old is not None, 'reviewed immutable old SQLite donor is required')
    sqlite['legacy_WAL_result'] = wal_check(image,old[1],work/'legacy-WAL',command,session_passed)
    util = json.loads(invoke(image,'/usr/local/bin/python',['/proof/libmount_identity.py'],mounts,command))
    e.require(util['mount_or_namespace_command_executed'] is False, 'namespace/mount invocation forbidden')
    curl=json.loads(invoke(image,'/usr/local/bin/python',['/proof/curl_identity.py'],mounts,command))
    original = exports/'probes/original-infocmp'
    e.require(e.file_sha(original)==records['ncurses']['original']['sha256'], 'original infocmp baseline differs')
    cases=[]
    input_sha = e.sha(e.canonical({str(p.relative_to(exports/'probes/terminfo')):e.file_sha(p)
                                for p in (exports/'probes/terminfo').rglob('*') if p.is_file()}))
    def sample(executable, flags):
        text=invoke(image,executable,[*flags,'-A','/native-probes/terminfo','rainbond-native'],mounts,command).decode()
        return '\n'.join(line for line in text.splitlines() if not line.startswith('#')).strip().encode()
    for flags in (['-1','-I'],['-1','-L'],['-1','-C']):
        expected=sample('/native-probes/original-infocmp',flags);actual=sample('/usr/bin/infocmp',flags)
        e.require(expected and actual==expected, 'actual benign infocmp output differs')
        cases.append({'arguments':flags,'input_sha256':input_sha,'expected_sha256':e.sha(expected),'actual_sha256':e.sha(actual)})
    ncurses={'normal_infocmp_functional_samples':{'binary_sha256':records['ncurses']['fixed_ELF']['sha256'],
             'test_source_sha256':e.file_sha(Path(__file__)),'cases':cases}}
    # Original reviewed ACL checks use only temporary scratch data and one CHOWN capability.
    acl_work=work/'acl-fresh';acl_work.mkdir(mode=0o700);acl_work.chmod(0o777)
    acl_mounts=[(root/'build/acl-security','/proof',True),(acl_work,'/acl-output',False)]
    invoke(image,'/usr/local/bin/python',['-B','/proof/check_normal.py','/acl-output/normal.json'],acl_mounts,command,cap_add=('CHOWN',))
    acl_raw=(acl_work/'normal.json').read_bytes()
    selected_mounts=[*acl_mounts,(PROBES/'acl_selected.py','/acl-selected.py',True)]
    invoke(image,'/usr/local/bin/python',['-B','/acl-selected.py','/acl-output/selected.json'],selected_mounts,command,env={'ARCHITECTURE':arch})
    selected_raw=(acl_work/'selected.json').read_bytes()
    acl={'value':json.loads(acl_raw),'raw_json':acl_raw.decode(),'sha256':e.sha(acl_raw),
         'checker_sha256':e.file_sha(root/'build/acl-security/check_normal.py'),
         'context':{'cap_drop':['ALL'],'cap_add':['CHOWN'],'network':'none','read_only':True,'no_new_privileges':True,'user':'0:0','seccomp':'runtime-default'},
         'selected_native':json.loads(selected_raw),'selected_raw_json':selected_raw.decode(),'selected_sha256':e.sha(selected_raw)}
    # Export the exact stopped final image as data; no collected ELF is invoked here.
    cid=command(['docker','create','--entrypoint','/bin/true',image]).decode().strip();flat=work/'final-rootfs.tar'
    try: command(['docker','export','--output',flat,cid],capture=False)
    finally: command(['docker','rm','--volumes',cid])
    unpacked=work/'final-rootfs';inventory=e.materialize(flat,unpacked)
    subject={'role':'rainbond','architecture':arch,'image':'docker.io/rainbond/rainbond:'+os.environ['VERSION']+'@'+image.rsplit('@',1)[1],
             'native_digest':image.rsplit('@',1)[1],'config_digest':config,
             'source_commit':command(['git','-C',root,'rev-parse','HEAD']).decode().strip()}
    metadata={'schema_version':1,'kind':'rainbond-original-rootfs-tar-metadata','subject':subject,'merged_tar_sha256':e.file_sha(flat),
              'merged_tree_sha256':inventory['tree_sha256'],'entries':inventory['archive_metadata_entries'],
              'entries_sha256':e.sha(e.canonical(inventory['archive_metadata_entries']))}
    scope=console.collect(unpacked,subject,metadata)
    for family in ('sqlite','util','ncurses','curl'):
        console.source_inputs(family,records[family],scope['installer_provenance'][family]['value'],scope,arch,sqlite['global'])
    census=console.physical_projection(scope)
    inventory={r['path']:r for r in scope['complete_rootfs_inventory']}
    def providers(rows):return {r['path']:inventory[r['path']]['sha256'] for r in rows if r.get('path')in inventory and inventory[r['path']].get('sha256')}
    common={'rootfs_census_sha256':census}
    perl_inc=scope['perl_Config_static_include_paths']
    if (unpacked/'usr/bin/perl').is_file():
        lines=invoke(image,'/usr/bin/perl',['/proof/perl_inc.pl'],mounts,command).decode().splitlines()
        e.require(1<len(lines)<=128 and lines[0].startswith('/'),'actual bounded Perl include metadata required')
        actual=(unpacked/lines[0].lstrip('/')).resolve()
        e.require(actual.is_relative_to(unpacked.resolve())and actual.is_file(),'actual Perl interpreter leaves final image')
        perl_inc={'interpreter':lines[0],'interpreter_sha256':e.file_sha(actual),'paths':lines[1:],
                  'include_path_observations':[{'path':path,'exists':(unpacked/path.lstrip('/')).exists()}for path in lines[1:]],
                  'Archive_Tar_imported':False}
    components={
      'CVE-2026-78409':{**common,'provider_files':providers([r for r in scope['all_ELF_files']if 'libmount.so' in r['path']]),
        'reviewed_source_scope_sha256':'9c203bc7be0257f2659e7d703c58855bdd1916c3b39f59f47da9340cf56c8ef3'},
      'CVE-2026-16742':{**common,'provider_files':providers(scope['systemd_home_candidates_and_activation']),
        'signed_reference_components_sha256':scope['signed_reference_components_sha256'],
        'all_ELF_source_classifications':[{'path':r['path'],'sha256':r['sha256'],'signed_public_payload_matches':inventory[r['path']].get('signed_public_payload_matches',[])}for r in scope['all_ELF_files']]},
      'CVE-2026-9538':{**common,'provider_files':providers(scope['all_perl_Archive_Tar_or_renamed_implementations']),
        'effective_INC_source':perl_inc},
      'CVE-2025-47273':{**common,'provider_files':providers([r for r in scope['global_static_feature_hits']if 'PackageIndex_lead'in r['feature_ids']]),
        'official_pip_wheel_sha256':'f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13',
        'pip_RECORD_inventory_sha256':e.sha(e.canonical(e.python_packages(unpacked))),
        'PackageIndex_source_classifications':[{'path':r['path'],'sha256':r['sha256'],'status':'requires_exact_code_scope_review'}for r in scope['global_static_feature_hits']if 'PackageIndex_lead'in r['feature_ids']]}}
    value={'sqlite':sqlite,'util':util,'ncurses':ncurses,'curl':curl,'acl':acl,'components':components,'native_scope_sha256':e.sha(e.canonical(scope)),
           'probe_source_sha256':{p.name:e.file_sha(p) for p in PROBES.iterdir() if p.is_file()}}
    console.runtime_inputs(scope,{'build_records':records,'runtime':value},arch)
    return value,{'scope':scope,'archive_metadata':metadata}
