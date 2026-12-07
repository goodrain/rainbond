"""Tool cold starts use the existing live artifact lease; no remote operations."""
from contextlib import redirect_stdout
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import zipfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import artifact_handoff
import artifact_receive
import client_config
import namespace
import phase_log
import relay
import relay_server
import release
from inventory_test import manifest
from relay_loader_test import registered_preparers
import server_archive


def elf(body=b'public test binary payload'):
    header=bytearray(64);header[:6]=b'\x7fELF\x02\x01';header[18:20]=(62).to_bytes(2,'little')
    return bytes(header)+body


class ToolHandoffTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name).resolve();self.home=self.root/'home';self.home.mkdir(mode=0o700)
        self.context=dict(release='v0.0.1-release',snapshot='1'*16,run_id='123456789',attempt=1,source='a'*40)
        self.shared,self.cache,self.task=namespace.paths(self.context,self.home)
        self.work=self.root/'work';self.work.mkdir(mode=0o700)
        self.body=elf();self.source=self.root/'public-tool';self.source.write_bytes(self.body)
        self.pin=namespace.sha(self.source);self.size=len(self.body);self.manifest_sha='b'*64
        self.origin=dict(kind='public-test-origin',sha256=self.pin)
        self.log=phase_log.Log('all',1)

    def run_tool(self,name='tosutil',cached=False,failure=None,bad_budget=False):
        case=self;calls=[];token='c'*64
        if cached:
            cas=self.cache/'blobs/sha256'/self.pin;cas.write_bytes(self.body);cas.chmod(0o400)
        class Session:
            def request(session,operation,**values):
                server_archive._held_lock(case.shared);calls.append(operation)
                if operation in ('client-info','crane-info'):
                    if failure=='stage' and len(calls)>2:
                        return dict(schema_version=1,state='pinned_client_missing',sha256=case.pin,bytes=0,elf_amd64=False)
                    return client_config.stage_existing_client(case.pin,home=case.home,which=lambda n:None,name=name)
                if operation in ('reserve-client','reserve-crane'):
                    marker=dict(schema_version=1,reservation_id=token,owner_pid=os.getpid(),context=case.context,
                                files={case.pin:case.size},manifest_sha256=case.manifest_sha,incoming_bytes=case.size,reserve_bytes=1024**3)
                    namespace.reserve_marker(case.shared,marker)
                    if bad_budget:return dict(reservation_id=token,files=marker['files'])
                    return dict(client_config.tool_transfer_budget(name,case.size,8*1024**3),reservation_id=token,files=marker['files'])
                raise AssertionError(operation)
        def handoff(**values):
            server_archive._held_lock(case.shared);calls.append('artifact')
            self.assertEqual(values['manifest_sha256'],case.manifest_sha)
            proof=json.loads((case.work/'tools'/name/'source.json').read_bytes())
            self.assertEqual(proof['kind'],'tool-handoff')
            self.assertEqual(proof['tool'],name)
            self.assertEqual(proof['lock_sha256'],'d'*64)
            self.assertEqual(values['provenance_sha256'],namespace.sha(case.work/'tools'/name/'source.json'))
            self.assertNotEqual(Path(values['plan_path']).name,'raw-plan.json')
            rows=json.loads(Path(values['plan_path']).read_bytes())['files']
            self.assertEqual(len(rows),1)
            if failure=='handoff':raise artifact_receive.Failure('zip_sha256')
            store=artifact_receive.ssh_receiver.Store(case.cache,reservation=token)
            try:
                store.begin(case.pin,case.size);store.put(0,case.body,case.pin);store.finish()
            finally:store.close()
            return dict(verified=True,plan_sha256=values['plan_sha'],files=rows,batches=[])
        error=None
        with server_archive.pack_lock(self.shared),patch.object(relay.ssh_transfer,'transfer',side_effect=AssertionError('slow SSH binary path used')):
            try:
                result=relay.ensure_tool(Session(),name,self.source,self.pin,self.size,context=self.context,
                    manifest_sha256=self.manifest_sha,lock_sha256='d'*64,source_proof=self.origin,
                    environment={},work=self.work,handoff=handoff,log=self.log)
            except Exception as caught:error=caught
        if error is not None:raise error
        return calls,result

    def test_cold_tosutil_and_crane_use_artifact_and_reverify_installed_elf(self):
        for name in ('tosutil','crane'):
            with self.subTest(name=name):
                self.body=elf(name.encode());self.source.write_bytes(self.body);self.pin=namespace.sha(self.source);self.size=len(self.body);self.origin['sha256']=self.pin
                calls,receipt=self.run_tool(name)
                expected='client' if name=='tosutil' else 'crane'
                self.assertEqual(calls,[expected+'-info','reserve-'+expected,'artifact',expected+'-info'])
                self.assertFalse(receipt['reused_server_tool']);self.assertTrue(receipt['verified'])
                self.assertEqual(namespace.sha(self.shared/'tools'/self.pin/name),self.pin)
                self.assertTrue(receipt['server_status']['elf_amd64'])

    def test_cached_exact_tool_is_reused_without_reservation_or_upload(self):
        calls,receipt=self.run_tool(cached=True)
        self.assertEqual(calls,['client-info']);self.assertTrue(receipt['reused_server_tool'])

    def test_handoff_and_post_install_failures_keep_specific_tool_stage(self):
        for failure in ('handoff','stage'):
            with self.subTest(failure=failure):
                self.work=self.root/('work-'+failure);self.work.mkdir(mode=0o700)
                # Separate owned roots avoid reusing the previous successful CAS.
                if (self.cache/'blobs/sha256'/self.pin).exists():(self.cache/'blobs/sha256'/self.pin).unlink()
                with self.assertRaises(relay.ToolFailure) as caught:self.run_tool(failure=failure)
                self.assertEqual((caught.exception.tool,caught.exception.phase),('tosutil',failure))
                self.assertNotIn('http',json.dumps(caught.exception.record()))

    def test_incomplete_tool_budget_fails_before_upload(self):
        with self.assertRaises(relay.ToolFailure) as caught:self.run_tool(bad_budget=True)
        self.assertEqual(caught.exception.phase,'reserve')

    def test_wrong_elf_or_sha_fails_at_source_before_any_session_request(self):
        self.source.write_bytes(b'not an ELF binary')
        with self.assertRaises(relay.ToolFailure) as caught:self.run_tool()
        self.assertEqual(caught.exception.phase,'source')

    def test_budget_reserves_zip_cas_and_staging_and_remains_bounded(self):
        for size in (64,20*1024**2,40*1024**2,256*1024**2):
            free=2*size+128*1024+1024**3
            budget=client_config.tool_transfer_budget('tosutil',size,free)
            self.assertEqual(budget['required_artifact_transfer_live_bytes'],free)
            self.assertEqual(budget['required_tool_stage_live_bytes'],2*size+1024**3)
            with self.assertRaises(ValueError):client_config.tool_transfer_budget('tosutil',size,free-1)
        for bad in (True,63,256*1024**2+1):
            with self.assertRaises(ValueError):client_config.tool_transfer_budget('tosutil',bad,8*1024**3)

    def test_crane_go_buildinfo_must_match_lock_and_actual_elf(self):
        tool=dict(module='github.com/google/go-containerregistry/cmd/crane',module_root='github.com/google/go-containerregistry',
                  package='./cmd/crane',version='v0.22.1')
        lock=dict(tools=dict(crane=tool))
        info=dict(Path=tool['module'],GoVersion='go1.25.0',Main=dict(Path=tool['module_root'],Version=tool['version'],Sum='h1:'+'A'*43+'='),
                  Settings=[dict(Key='GOOS',Value='linux'),dict(Key='GOARCH',Value='amd64')])
        environments=[]
        def inspect(argv,**kwargs):
            self.assertEqual(argv[:4],['go','version','-m','-json']);environments.append(kwargs['env'])
            return subprocess.CompletedProcess(argv,0,stdout=json.dumps(info).encode())
        with patch.object(relay.shutil,'which',return_value=str(self.source)):
            source,pin,size,origin=relay.crane_tool(lock,dict(PATH=os.defpath,GH_TOKEN='PUBLIC-TEST-API',TOS_SECRET_KEY='PUBLIC-TEST-TOS'),runner=inspect)
            self.assertEqual((source,pin,size),(self.source,self.pin,self.size))
            self.assertEqual(origin['version'],tool['version']);self.assertEqual(origin['module_sum'],info['Main']['Sum'])
            self.assertFalse(any(k in environments[0] for k in ('GH_TOKEN','TOS_SECRET_KEY')))
            info['Main']['Version']='v0.21.0'
            with self.assertRaises(relay.ToolFailure) as caught:relay.crane_tool(lock,{},runner=inspect)
            self.assertEqual((caught.exception.tool,caught.exception.phase),('crane','source'))

    def package_case(self, images=False, fail_tool=None):
        with registered_preparers():return self._package_case(images,fail_tool)

    def _package_case(self, images=False, fail_tool=None):
        tos=self.root/'tosutil';tos.write_bytes(elf(b'tosutil fixture'));tos_pin=namespace.sha(tos)
        crane=self.root/'crane';crane.write_bytes(elf(b'crane fixture'));crane_pin=namespace.sha(crane)
        lock=self.root/'lock';lock.write_bytes(namespace.canonical(dict(preparer_sha256=release.preparer_hashes())))
        value=manifest();value.update(release=self.context['release'],snapshot=self.context['snapshot'],lock_sha256=namespace.sha(lock),
             dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies')
        if images:value.update(images={'builder':'registry.cn-hangzhou.aliyuncs.com/goodrain/test@sha256:'+'a'*64},image_architectures={'builder':['amd64','arm64']})
        path=self.root/'manifest';path.write_bytes(namespace.canonical(value));manifest_sha=namespace.sha(path)
        args=SimpleNamespace(kind='images'if images else'metadata',architecture='all',manifest=path,lock=lock,work_dir=self.work/'package',
            output=self.root/'part',tos_prefix='tos://public-test/cnb',mirrors=[],previous_manifest=self.root/'absent',previous_lock=self.root/'absent',repo=self.root,console=None)
        env=dict(GITHUB_RUN_ID=self.context['run_id'],GITHUB_RUN_ATTEMPT='1',GITHUB_SHA=self.context['source'],TOSUTIL_SHA256=tos_pin,TOSUTIL_URL='https://public.tos.volces.com/tosutil')
        calls=[];case=self
        class Session:
            def __init__(session,*a,**kw):pass
            def __enter__(session):session.lock=server_archive.pack_lock(case.shared);session.lock.__enter__();return session
            def __exit__(session,*error):session.lock.__exit__(None,None,None)
            def request(session,operation,**kwargs):
                server_archive._held_lock(case.shared);calls.append(operation)
                if operation in('client-info','crane-info'):
                    name='tosutil'if operation=='client-info'else'crane';pin=tos_pin if name=='tosutil'else crane_pin
                    return client_config.stage_existing_client(pin,home=case.home,which=lambda n:None,name=name)
                if operation in('reserve-client','reserve-crane'):
                    name='tosutil'if operation=='reserve-client'else'crane';pin=tos_pin if name=='tosutil'else crane_pin
                    size=kwargs['bytes'];token=hashlib.sha256(name.encode()).hexdigest()
                    namespace.reserve_marker(case.shared,dict(schema_version=1,reservation_id=token,owner_pid=os.getpid(),context=case.context,
                         files={pin:size},manifest_sha256=manifest_sha,incoming_bytes=size,reserve_bytes=1024**3))
                    return dict(client_config.tool_transfer_budget(name,size,8*1024**3),reservation_id=token,files={pin:size})
                if operation=='plan':return {}
                if operation=='client-gate':return dict(stat_succeeded=True,memfd_config_read_accepted=True)
                if operation=='reserve':return dict(reservation_id='d'*64,files={})
                if operation=='complete':return dict(schema_version=1,kind=args.kind)
                raise AssertionError(operation)
        def fetch(server_plan,image_inventory,destination,fetcher):
            destination.mkdir(mode=0o700);return dict(schema_version=1,files=[])
        def handoff(**values):
            server_archive._held_lock(case.shared)
            proof=json.loads((Path(values['plan_path']).parent/'source.json').read_bytes());name=proof['tool'];calls.append('artifact_'+name)
            case.assertEqual(proof['kind'],'tool-handoff');case.assertEqual(values['provenance_sha256'],namespace.sha(Path(values['plan_path']).parent/'source.json'))
            if fail_tool==name:raise artifact_receive.Failure('zip_sha256')
            rows=json.loads(Path(values['plan_path']).read_bytes())['files']
            for row in rows:
                body=(values['data_root']/row['path']).read_bytes();store=artifact_receive.ssh_receiver.Store(case.cache,reservation=values['reservation'])
                try:store.begin(row['sha256'],row['size']);store.put(0,body,hashlib.sha256(body).hexdigest());store.finish()
                finally:store.close()
            return dict(verified=True,plan_sha256=values['plan_sha'],files=rows,batches=[])
        with redirect_stdout(io.StringIO()),patch.object(relay.relay_transport,'Session',Session), \
             patch.object(relay,'tool',return_value=(tos,tos_pin,tos.stat().st_size)), \
             patch.object(relay,'crane_tool',return_value=(crane,crane_pin,crane.stat().st_size,dict(kind='versioned-go-buildinfo',version='v0.22.1',sha256=crane_pin))), \
             patch.object(relay.registry_metadata,'fetch_metadata',return_value=dict(blob_sources={})), \
             patch.object(relay.registry_metadata,'download_missing',side_effect=fetch),patch.object(relay.release,'verify_prepared'), \
             patch.object(relay,'opaque_config',return_value=bytearray(b'public config')) as config,patch.object(relay.ssh_transfer,'transfer') as ssh:
            if fail_tool:
                with case.assertRaises(relay.ToolFailure) as caught:relay.package(args,env,handoff=handoff)
                case.assertEqual((caught.exception.tool,caught.exception.phase),(fail_tool,'handoff'));config.assert_not_called()
            else:
                part=relay.package(args,env,handoff=handoff);case.assertEqual(part['kind'],args.kind)
            case.assertEqual(ssh.call_count,1);case.assertEqual(Path(ssh.call_args.args[0]).name,'bootstrap.json')
        return calls

    def test_package_cold_tosutil_has_no_binary_ssh_path(self):
        calls=self.package_case()
        self.assertEqual(calls[:4],['client-info','reserve-client','artifact_tosutil','client-info'])
        self.assertLess(calls.index('artifact_tosutil'),calls.index('plan'))

    def test_domestic_images_cold_crane_has_separate_tool_artifact_before_raw_plan(self):
        calls=self.package_case(images=True)
        self.assertEqual(calls[:8],['client-info','reserve-client','artifact_tosutil','client-info','crane-info','reserve-crane','artifact_crane','crane-info'])
        self.assertLess(calls.index('artifact_crane'),calls.index('plan'))

    def test_cold_crane_failure_stops_before_raw_plan_or_tos_config(self):
        calls=self.package_case(images=True,fail_tool='crane')
        self.assertNotIn('plan',calls);self.assertNotIn('complete',calls)

    def test_server_tool_reservations_hold_lease_and_return_bounded_artifact_budget(self):
        raw=b'public manifest fixture';manifest_sha=hashlib.sha256(raw).hexdigest();(self.cache/'blobs/sha256'/manifest_sha).write_bytes(raw)
        class Transaction:
            def __init__(tx,*a,**kw):pass
            def close(tx):pass
        initial=dict(context=self.context,manifest_sha256=manifest_sha,kind='metadata',architecture='all',mirrors=[],tos_prefix='tos://public-test/cnb',
          client_sha256='1'*64,verified_memfd_client_sha256='1'*64,previous_manifest_sha256=None,previous_lock_sha256=None,image_metadata=[],crane_sha256='2'*64,blob_sources={})
        commands=[dict(operation='reserve-client',bytes=20*1024**2),dict(operation='reserve-crane',bytes=40*1024**2),dict(operation='quit')]
        out=io.BytesIO()
        with patch.object(relay_server.server_metadata,'Metadata',Transaction):
            code=relay_server.serve(initial,io.BytesIO(b''.join(namespace.canonical(v)+b'\n' for v in commands)),out,home=self.home)
        self.assertEqual(code,0)
        for row in map(json.loads,out.getvalue().splitlines()):
            if row.get('operation') in('reserve-client','reserve-crane'):
                budget=row['value'];name='tosutil'if row['operation']=='reserve-client'else'crane';pin=initial['client_sha256']if name=='tosutil'else initial['crane_sha256']
                client_config.validate_tool_budget(budget,name,pin,budget['incoming_bytes'])
                self.assertLess(len(namespace.canonical(row)),client_config.TOOL_FRAME)
        marker=json.loads((self.shared/'.cnb-transfer-reservation.json').read_bytes())
        self.assertEqual(marker['context'],self.context);self.assertEqual(marker['files'],{'2'*64:40*1024**2})

    def test_job_artifact_quota_and_time_are_shared_across_tool_and_raw_calls(self):
        extra=('artifact_handoff.py','artifact_receive.py','artifact_upload.py')
        with patch.object(release,'PREPARER_FILES',(*release.PREPARER_FILES,*(n for n in extra if n not in release.PREPARER_FILES))):
            lock=self.root/'ledger-lock';lock.write_bytes(namespace.canonical(dict(preparer_sha256=release.preparer_hashes())))
            args=SimpleNamespace(architecture='all',artifact_upload_action='public-test-bundle',lock=lock,handoff_max_artifacts=2,handoff_timeout_seconds=2000)
            seen=[];uploads=[]
            def transfer(**values):
                seen.append((values['max_artifacts'],values['total_timeout_seconds']))
                if values['max_artifacts']==0:raise artifact_handoff.ArtifactCapacity(1,0)
                values['upload']('public-test',self.root);return dict(verified=True,batches=[{}])
            def package(args,env,log,*,handoff):
                for _ in range(3):handoff(work_root=self.work)
            import artifact_upload
            with patch.object(relay,'_package',side_effect=package),patch.object(artifact_handoff,'transfer',side_effect=transfer), \
                 patch.object(artifact_upload,'action_upload',side_effect=lambda *a:uploads.append(1)or{'id':1,'digest':'a'*64}), \
                 patch.object(relay.time,'monotonic',side_effect=[0,10,20,30]),self.assertRaises(artifact_handoff.ArtifactCapacity):
                relay.package(args,dict(GITHUB_RUN_ATTEMPT='1'))
        self.assertEqual(seen,[(2,1990),(1,1980),(0,1970)]);self.assertEqual(len(uploads),2)

    def test_twenty_and_forty_mb_tools_use_one_well_populated_request_wave(self):
        for size in(20*1024**2+128*1024,40*1024**2+128*1024):
            width,ranges=artifact_receive.range_layout(size)
            self.assertGreaterEqual(len(ranges),30);self.assertLessEqual(len(ranges),32)
            self.assertEqual(sum(b-a+1 for a,b in ranges),size)
            self.assertLess(width,4*1024**2)

    def test_real_local_http_tool_zip_verifies_and_installs_under_tool_reservation(self):
        import artifact_handoff_test as sockets
        self.body=elf(b'public tool fixture'*65536);self.source.write_bytes(self.body)
        self.pin=namespace.sha(self.source);self.size=len(self.body)
        plan=self.work/'tool-plan';plan.write_bytes(namespace.canonical(dict(schema_version=1,files=[dict(path=self.source.name,sha256=self.pin,size=self.size)])))
        proof=self.work/'source.json';proof.write_bytes(namespace.canonical(dict(kind='tool-handoff',tool='tosutil')))
        batch=artifact_handoff.plan_batches(plan,namespace.sha(plan),self.source.parent,self.context,self.manifest_sha,namespace.sha(proof))[0]
        stream=io.BytesIO()
        with zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_STORED) as archive:archive.writestr(self.pin,self.body)
        raw=stream.getvalue();token='c'*64
        value=dict(schema_version=2,batch=batch,reservation_id=token,url='https://fixture.blob.core.windows.net/tool?sig=PUBLIC-FIXTURE',
                   url_issued_at_epoch_ms=round(time.time()*1000),zip_bytes=len(raw),zip_sha256=hashlib.sha256(raw).hexdigest())
        with server_archive.pack_lock(self.shared):
            namespace.reserve_marker(self.shared,dict(schema_version=1,reservation_id=token,owner_pid=os.getpid(),context=self.context,
                files={self.pin:self.size},manifest_sha256=self.manifest_sha,incoming_bytes=self.size,reserve_bytes=1024**3))
            with sockets.ArtifactHandoffTests.server(self,raw) as (opener,state):
                result=artifact_receive.receive(value,self.cache,opener=opener)
            artifact_handoff.check_receipt(result,value)
            installed=client_config.stage_existing_client(self.pin,home=self.home,which=lambda name:None)
        self.assertGreater(state['peak'],1);self.assertTrue(installed['elf_amd64']);self.assertEqual(installed['sha256'],self.pin)

    def test_source_provenance_sha_mismatch_stops_before_tool_status(self):
        self.origin['sha256']='0'*64
        with self.assertRaises(relay.ToolFailure) as caught:self.run_tool()
        self.assertEqual(caught.exception.phase,'source')

    def test_server_rejects_old_size_only_space_before_tool_marker(self):
        raw=b'public manifest';manifest_sha=hashlib.sha256(raw).hexdigest();(self.cache/'blobs/sha256'/manifest_sha).write_bytes(raw)
        class Transaction:
            def __init__(tx,*a,**kw):pass
            def close(tx):pass
        initial=dict(context=self.context,manifest_sha256=manifest_sha,kind='metadata',architecture='all',mirrors=[],tos_prefix='tos://public-test/cnb',
          client_sha256='1'*64,verified_memfd_client_sha256='1'*64,previous_manifest_sha256=None,previous_lock_sha256=None,image_metadata=[],crane_sha256=None,blob_sources={})
        size=40*1024**2;out=io.BytesIO()
        with patch.object(relay_server.server_metadata,'Metadata',Transaction), \
             patch.object(relay_server.shutil,'disk_usage',return_value=SimpleNamespace(free=size+1024**3)), \
             patch.object(relay_server.namespace,'reserve_marker') as marker:
            code=relay_server.serve(initial,io.BytesIO(namespace.canonical(dict(operation='reserve-client',bytes=size))+b'\n'),out,home=self.home)
        self.assertEqual(code,2);self.assertEqual(json.loads(out.getvalue().splitlines()[-1])['phase'],'reserve-client')
        marker.assert_not_called()

    def test_tool_staging_keeps_reserve_and_failed_temp_does_not_poison_cache(self):
        cached=self.cache/'blobs/sha256'/self.pin;cached.write_bytes(self.body);cached.chmod(0o400)
        target=self.shared/'tools'/self.pin/'tosutil'
        with patch.object(client_config.shutil,'disk_usage',return_value=SimpleNamespace(free=1024**3)),self.assertRaises(ValueError):
            client_config.stage_existing_client(self.pin,home=self.home,which=lambda n:None)
        self.assertFalse(target.exists());self.assertEqual(namespace.sha(cached),self.pin)
        with patch.object(client_config.os,'fsync',side_effect=OSError('public synthetic fsync failure')),self.assertRaises(OSError):
            client_config.stage_existing_client(self.pin,home=self.home,which=lambda n:None)
        self.assertFalse(target.exists());self.assertFalse(list(target.parent.glob('.tool-stage-*')))
        result=client_config.stage_existing_client(self.pin,home=self.home,which=lambda n:None)
        self.assertTrue(result['elf_amd64']);self.assertEqual(namespace.sha(target),self.pin)

    def test_cli_reports_fixed_tool_phase_without_exception_or_url_text(self):
        argv=['relay.py','package','--manifest','public-manifest','--lock','public-lock','--kind','images','--architecture','all',
              '--work-dir','public-work','--output','public-result','--tos-prefix','tos://public-test/cnb']
        output=io.StringIO()
        with patch.object(sys,'argv',argv),patch.object(relay,'package',side_effect=relay.ToolFailure('crane','handoff','artifact_zip_sha256')),redirect_stdout(output):
            self.assertEqual(relay.main(),2)
        self.assertEqual(json.loads(output.getvalue()),dict(stage='relay_tool_failed',tool='crane',phase='handoff',cause='artifact_zip_sha256',exit_code=2))

if __name__=='__main__':unittest.main()
