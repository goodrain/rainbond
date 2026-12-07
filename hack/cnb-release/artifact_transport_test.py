"""Exercise pinned bootstrap, explicit uploader, continuous lease and source gates."""
import base64
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import artifact_acceptance as acceptance
import artifact_handoff as h
import artifact_receive as r
import artifact_upload as upload
import artifact_handoff_test as fixtures
HERE=fixtures.HERE
import namespace
import ssh_transfer

class ArtifactTransportTests(unittest.TestCase):
    setUp=fixtures.ArtifactHandoffTests.setUp
    lease=fixtures.ArtifactHandoffTests.lease
    server=fixtures.ArtifactHandoffTests.server
    archive=fixtures.ArtifactHandoffTests.archive
    value=fixtures.ArtifactHandoffTests.value
    def pins(self):
        names=set((*h.MODULES,*acceptance.LEASE_MODULES,'artifact_acceptance','ssh_auth','ssh_chunks','ssh_transfer','artifact_handoff','artifact_upload','phase_log'))
        return {name+'.py':namespace.sha(HERE/(name+'.py')) for name in names}

    def test_real_pinned_receiver_process_stdin_and_bounded_receipt(self):
        raw=self.archive();value=self.value(raw);pins={name+'.py':namespace.sha(HERE/(name+'.py')) for name in h.MODULES}
        seen={}
        @contextmanager
        def connection(env):yield {},'unused',None,{'PATH':os.defpath,'HOME':str(self.home)}
        with self.lease(),self.server(raw) as (opener,_):
            # Replace only the transport endpoint in the test; actual sealed modules and framing run in a child.
            def command(credentials,endpoint,known,source):
                seen['source']=source
                # urllib adapter is kept in the test harness, outside pinned receiver source.
                server=next(cell.cell_contents for cell in opener.__closure__ if hasattr(cell.cell_contents,'server_port'))
                adapter="""import urllib.request
_real=urllib.request.OpenerDirector.open
def _local(self,request,*args,**kwargs):
 if getattr(request,'full_url','').startswith('https://fixture.blob.core.windows.net/'):
  request=urllib.request.Request('http://127.0.0.1:PORT/blob',headers=dict(request.header_items()))
 return _real(self,request,*args,**kwargs)
urllib.request.OpenerDirector.open=_local
""".replace('PORT',str(server.server_port))
                return [sys.executable,'-I','-B','-c',adapter+source]
            with patch.object(h,'artifact',return_value=value),patch.object(ssh_transfer,'connection',connection),patch.object(ssh_transfer,'command',command):
                result=h.pull(self.batch,{'id':7,'digest':value['zip_sha256']},{},self.reservation,HERE,pins)
        self.assertTrue(result['verified']);self.assertNotIn('PUBLIC-URL-CANARY',seen['source'])
        changed=json.loads(json.dumps(result));changed['files'][0]['size']+=1
        with self.assertRaises(ValueError):h.check_receipt(changed,value)
        changed={**result,'injected_url':self.url}
        with self.assertRaises(ValueError):h.check_receipt(changed,value)
        with self.assertRaises(ValueError):h.bootstrap(HERE,{**pins,'artifact_receive.py':'0'*64})

    def test_action_callback_runs_real_node_without_ssh_tos_or_api_credentials(self):
        script=self.root/'action.js'
        script.write_text("""const fs=require('fs');
if(process.env.GH_TOKEN||process.env.CNB_TRANSFER_SSH_PASSWORD||process.env.TOS_SECRET_KEY)process.exit(3);
if(process.env['INPUT_COMPRESSION-LEVEL']!=='0'||process.env.INPUT_OVERWRITE!=='false')process.exit(4);
fs.appendFileSync(process.env.GITHUB_OUTPUT,'artifact-id<<ghadelimiter_fixture\\n123\\nghadelimiter_fixture\\nartifact-digest='+ 'a'.repeat(64)+'\\nartifact-url=https://github.com/public/fixture\\n');
""")
        env=dict(PATH=os.environ['PATH'],ACTIONS_RUNTIME_TOKEN='PUBLIC-RUNTIME-CANARY',ACTIONS_RESULTS_URL='https://results.invalid',
                 GITHUB_RUN_ID=self.context['run_id'],GH_TOKEN='PUBLIC-API-CANARY',CNB_TRANSFER_SSH_PASSWORD='PUBLIC-SSH-CANARY',TOS_SECRET_KEY='PUBLIC-TOS-CANARY')
        with h.stage_batch(self.batch,self.data,self.root) as stage:
            with patch.object(upload,'ACTION_SHA256',namespace.sha(script)):
                result=upload.action_upload(h.artifact_name(self.batch),stage,env,script)
                self.assertEqual(result,dict(id=123,digest='a'*64))
            with self.assertRaises(ValueError):upload.action_upload(h.artifact_name(self.batch),stage,env,script)
            with patch.object(upload,'ACTION_SHA256',namespace.sha(script)),self.assertRaises(ValueError):upload.action_upload(h.artifact_name(self.batch),stage,{},script)

    def test_new_acceptance_lease_process_holds_common_lock_and_cleans_only_own_marker(self):
        @contextmanager
        def connection(env):yield {},'unused',None,{'PATH':os.defpath,'HOME':str(self.home)}
        def command(credentials,endpoint,known,source):
            self.assertLessEqual(len(source.encode()),65536)
            return [sys.executable,'-I','-B','-c',source]
        initial=dict(context=self.context,files={row['sha256']:row['size'] for row in self.rows},manifest_sha256='c'*64)
        with patch.object(ssh_transfer,'connection',connection),patch.object(ssh_transfer,'command',command):
            with acceptance.lease({},initial,HERE,self.pins()) as budget:
                self.assertEqual(budget['files'],initial['files'])
                import fcntl
                with (self.shared/'.cnb-pack.lock').open('rb') as lock:
                    with self.assertRaises(BlockingIOError):fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                marker=json.loads((self.shared/'.cnb-transfer-reservation.json').read_bytes())
                self.assertEqual(marker['context'],self.context)
        self.assertFalse((self.shared/'.cnb-transfer-reservation.json').exists())

    def test_transfer_uploads_only_one_stage_at_a_time_and_checks_extra_disk(self):
        raw=self.archive();value=self.value(raw)
        with self.lease(),self.server(raw) as (opener,_):result=r.receive(value,self.cache,opener=opener)
        budget=dict(reservation_id=self.reservation,files={x['sha256']:x['size'] for x in self.rows},available_bytes=10**12,
                    required_transfer_live_bytes=1024**3,required_package_live_bytes=1024**3)
        calls=[]
        def provider(name,stage):
            calls.append((name,stage));self.assertEqual(len(list(self.root.glob('artifact-stage-*'))),1)
            self.assertEqual(len(list(stage.iterdir())),7)
            return dict(id=7,digest=value['zip_sha256'])
        kwargs=dict(context=self.context,manifest_sha256='c'*64,provenance_sha256='d'*64,reservation=self.reservation,budget=budget,
                    source_root=HERE,pins={name+'.py':namespace.sha(HERE/(name+'.py')) for name in h.MODULES},upload=provider,work_root=self.root)
        with patch.object(h,'pull',return_value=result):receipt=h.transfer(self.plan,self.plan_sha,self.data,{},**kwargs)
        self.assertTrue(receipt['verified']);self.assertEqual(receipt['uploaded_bytes'],700000);self.assertFalse(calls[0][1].exists())
        budget['available_bytes']=1024**3
        with self.assertRaises(ValueError):h.transfer(self.plan,self.plan_sha,self.data,{},**kwargs)

    def test_bad_cached_prefix_does_not_silently_overwrite(self):
        raw=self.archive()
        with self.lease():
            store=r.ssh_receiver.Store(self.cache,reservation=self.reservation);row=self.rows[0]
            store.begin(row['sha256'],row['size']);body=b'x'*65536
            store.put(0,body,hashlib.sha256(body).hexdigest());store.close()
            with self.server(raw) as (opener,_),self.assertRaises(ValueError):r.receive(self.value(raw),self.cache,opener=opener)
        self.assertEqual((self.cache/'partial'/(row['sha256']+'.part')).read_bytes(),body)

    def test_receiver_observes_lease_loss_during_download(self):
        raw=self.archive()
        with self.lease(),self.server(raw) as (opener,_):
            def lose(request,**kwargs):
                response=opener(request,**kwargs)
                marker=self.shared/'.cnb-transfer-reservation.json'
                value=json.loads(marker.read_bytes());value['context']['attempt']=2;marker.write_bytes(namespace.canonical(value))
                return response
            with self.assertRaises(ValueError):r.receive(self.value(raw),self.cache,opener=lose)
        self.assertFalse(list((self.cache/'blobs/sha256').iterdir()))

    def test_entire_narrow_acceptance_locally_uses_two_real_control_processes(self):
        import contextlib
        import zipfile
        home=self.root/'acceptance-home';home.mkdir(mode=0o700)
        work=self.root/'acceptance-work';state={}
        @contextmanager
        def connection(env):yield {},'unused',None,{'PATH':os.defpath,'HOME':str(home)}
        with contextlib.ExitStack() as stack:
            def provider(name,stage,env,action):
                archive=io.BytesIO()
                with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_STORED) as z:
                    for file in sorted(stage.iterdir()):z.writestr(file.name,file.read_bytes())
                raw=archive.getvalue();opener,_=stack.enter_context(self.server(raw));state['opener']=opener
                context=dict(self.context,snapshot='0'*16,release='v0.0.0-release')
                plan=work/'plan.json';sha=namespace.sha(plan)
                state['batch']=h.plan_batches(plan,sha,work/'data',context,sha,sha)[0]
                state['raw']=raw
                return dict(id=7,digest=hashlib.sha256(raw).hexdigest())
            def artifact(batch,uploaded,env,reservation):
                return r.validate(dict(schema_version=2,batch=batch,reservation_id=reservation,url=self.url,url_issued_at_epoch_ms=round(time.time()*1000),
                    zip_bytes=len(state['raw']),zip_sha256=uploaded['digest']))
            def command(credentials,endpoint,known,source):
                if state.get('opener'):
                    server=next(cell.cell_contents for cell in state['opener'].__closure__ if hasattr(cell.cell_contents,'server_port'))
                    adapter="import urllib.request\n_real=urllib.request.OpenerDirector.open\ndef _local(self,request,*args,**kwargs):\n if getattr(request,'full_url','').startswith('https://fixture.blob.core.windows.net/'):\n  request=urllib.request.Request('http://127.0.0.1:%s/blob',headers=dict(request.header_items()))\n return _real(self,request,*args,**kwargs)\nurllib.request.OpenerDirector.open=_local\n"%server.server_port
                    source=adapter+source
                return [sys.executable,'-I','-B','-c',source]
            env=dict(GITHUB_RUN_ID=self.context['run_id'],GITHUB_RUN_ATTEMPT='1',GITHUB_SHA=self.context['source'],GITHUB_STEP_SUMMARY=str(self.root/'acceptance-summary'))
            with patch.object(ssh_transfer,'connection',connection),patch.object(ssh_transfer,'command',command),patch.object(upload,'action_upload',provider),patch.object(h,'artifact',artifact):
                result=acceptance.run(work,'unused',self.pins(),env)
        self.assertTrue(result['verified']);self.assertTrue(result['test_only']);self.assertEqual(len(result['files']),7)
        self.assertEqual(json.loads((work/'result.json').read_bytes()),result)
        self.assertFalse((home/'cnb-transfer/.cnb-transfer-reservation.json').exists())

    def test_proposed_production_fingerprint_requires_exact_added_source_set(self):
        import release
        extra=('artifact_handoff.py','artifact_receive.py','artifact_upload.py')
        with patch.object(release,'PREPARER_FILES',(*release.PREPARER_FILES,*(name for name in extra if name not in release.PREPARER_FILES))):
            hashes=release.preparer_hashes();release.verify_preparers(hashes)
            changed=dict(hashes);changed['artifact_receive.py']='0'*64
            with self.assertRaises(ValueError):release.verify_preparers(changed)
            del hashes['artifact_upload.py']
            with self.assertRaises(ValueError):release.verify_preparers(hashes)

    def test_safe_failure_phase_survives_actual_receiver_bootstrap(self):
        @contextmanager
        def connection(env):yield {},'unused',None,{'PATH':os.defpath,'HOME':str(self.home)}
        def command(credentials,endpoint,known,source):
            self.assertLessEqual(len(source.encode()),65536)
            return [sys.executable,'-I','-B','-c',source]
        value=self.value(self.archive());pins={name+'.py':namespace.sha(HERE/(name+'.py')) for name in h.MODULES}
        with patch.object(ssh_transfer,'connection',connection),patch.object(ssh_transfer,'command',command),patch.object(h,'artifact',return_value=value):
            with self.assertRaises(r.Failure) as caught:h.pull(self.batch,{'id':7,'digest':value['zip_sha256']},{},self.reservation,HERE,pins)
        self.assertEqual(caught.exception.record(),dict(stage='artifact_handoff_failed',phase='lease',exit_code=2))

if __name__=='__main__':unittest.main()
