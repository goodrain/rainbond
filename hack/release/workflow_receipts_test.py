import hashlib
import io
import json
import stat
import unittest
import zipfile

import workflow_receipts as receipts


class WorkflowReceiptTests(unittest.TestCase):
    def fixture(self):
        body = {'kind': 'fixture-result', 'ready': False}
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive: archive.writestr('result.json', json.dumps(body))
        raw = stream.getvalue()
        run = dict(id=900, run_attempt=1, head_sha='a'*40, path='.github/workflows/fixture.yml',
                   event='workflow_dispatch', head_branch='main', status='completed', conclusion='success',
                   repository={'full_name': 'goodrain/rainbond'})
        artifact = dict(id=77, name='fixture-result-900-1', expired=False, size_in_bytes=len(raw),
                        digest='sha256:'+hashlib.sha256(raw).hexdigest(), workflow_run={'id':900,'head_sha':'a'*40})
        calls=[]
        class Resolver:
            def api(self, path):
                calls.append(path)
                if '/artifacts?' in path: return {'artifacts':[artifact]}
                if path.endswith('/zip'): return {'redirect':'https://fixture.blob.core.windows.net/archive'}
                if '/attempts/' in path: return run
                return run
            def public(self, url, limit): return raw
        def api(method,path,value):
            calls.append((method,path,value))
            return {'path':'.github/workflows/fixture.yml','state':'active'} if method=='GET' else {'workflow_run_id':900}
        return body,run,artifact,raw,Resolver(),api,calls

    def test_exact_returned_run_artifact_digest_and_original_bytes_are_used(self):
        body,run,artifact,raw,resolver,api,calls=self.fixture()
        receipt=receipts.dispatch('fixture.yml',{'source':'fixture'},api)
        value,reference=receipts.result(receipt,'fixture.yml','a'*40,'fixture-result-{run_id}-{attempt}',
                                        'result.json',resolver)
        self.assertEqual(value,body)
        self.assertEqual(reference['run_id'],900)
        self.assertEqual(reference['artifact_id'],77)
        self.assertEqual(reference['sha256'],hashlib.sha256(json.dumps(body).encode()).hexdigest())
        self.assertEqual(len([c for c in calls if isinstance(c,tuple) and c[0]=='POST']),1)

    def test_wrong_original_workflow_source_attempt_or_failure_never_yields_result(self):
        for key,value in [('head_sha','b'*40),('path','.github/workflows/other.yml'),
                          ('run_attempt',2),('conclusion','failure')]:
            _,run,_,_,resolver,api,_=self.fixture();receipt=receipts.dispatch('fixture.yml',{},api)
            run[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):
                receipts.result(receipt,'fixture.yml','a'*40,'fixture-result-{run_id}-{attempt}','result.json',resolver)

    def test_artifact_identity_digest_and_expiration_are_checked(self):
        for key,value in [('name','different'),('expired',True),('digest','sha256:'+'f'*64)]:
            _,_,artifact,_,resolver,api,_=self.fixture();receipt=receipts.dispatch('fixture.yml',{},api)
            artifact[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):
                receipts.result(receipt,'fixture.yml','a'*40,'fixture-result-{run_id}-{attempt}','result.json',resolver)

    def test_missing_dispatch_id_no_latest_run_guess_and_bounded_wait(self):
        with self.assertRaises(ValueError):receipts.dispatch('fixture.yml',{},lambda *a:{'path':'.github/workflows/fixture.yml','state':'active'})
        _,run,_,_,resolver,api,_=self.fixture();receipt=receipts.dispatch('fixture.yml',{},api)
        run.update(status='in_progress',conclusion=None)
        ticks=[0]
        with self.assertRaises(ValueError):
            receipts.result(receipt,'fixture.yml','a'*40,'fixture-result-{run_id}-{attempt}','result.json',resolver,
                            wait_seconds=1,clock=lambda:ticks[0],pause=lambda duration:ticks.__setitem__(0,ticks[0]+duration))

    def test_changed_reviewed_main_stops_before_creating_a_run(self):
        _,_,_,_,_,api,calls=self.fixture()
        with self.assertRaisesRegex(ValueError,'reviewed preparation source'):
            receipts.dispatch('fixture.yml',{},api,source_sha='a'*40)
        self.assertFalse(any(isinstance(c,tuple)and c[0]=='POST'for c in calls))

    def test_zip_paths_links_and_duplicate_names_rejected(self):
        for name,mode,duplicate in [('../result.json',0,False),('result.json',stat.S_IFLNK,False),('result.json',0,True)]:
            stream=io.BytesIO()
            with zipfile.ZipFile(stream,'w')as archive:
                item=zipfile.ZipInfo(name);item.external_attr=mode<<16;archive.writestr(item,b'{}')
                if duplicate:archive.writestr(name,b'{}')
            with self.subTest(name=name,duplicate=duplicate),self.assertRaises(ValueError):
                receipts.metadata(stream.getvalue(),'result.json')


if __name__=='__main__':unittest.main()
