import copy,hashlib,io,json,pathlib,tempfile,unittest
import calico_repair,sdk_sources,offline_sdk,server_offline_continuation as server
import offline_set,offline_set_test as bootstrap_fixture

class Response(io.BytesIO):
    status=200
    def __init__(self,body,url):super().__init__(body);self.url=url;self.headers={'Content-Length':str(len(body))}
    def geturl(self):return self.url

# capability_id: rainbond.release.calico-original-checksum-repair
class RepairTests(unittest.TestCase):
    def fixture(self):
        name='rke2-images-calico.linux-amd64.tar.zst';version='v1.30.4+rke2r1';body=b'official pinned release bytes';digest=hashlib.sha256(body).hexdigest()
        base='https://pkg.rainbond.com/rke2/releases/download/'+version+'/'
        text=(digest+'  '+name+'\n').encode();plan=[{'Name':'sha256sum-amd64.txt','URLs':[base+'sha256sum-amd64.txt'],'Required':False,'SHA256':''},{'Name':name,'URLs':[base+name],'Required':False,'SHA256':''}]
        objects={plan[0]['URLs'][0]:text,plan[1]['URLs'][0]:b'wrong cloud bytes'}
        result=sdk_sources.resolve(plan,'amd64','1'*40,'2'*64,'3'*64,'4'*64,opener=lambda r,timeout:Response(objects[r.full_url],r.full_url))
        return name,body,digest,text,plan,result

    def test_bad_known_cloud_is_not_success_and_official_candidate_is_derived(self):
        name,body,digest,text,plan,result=self.fixture()
        self.assertFalse(result['complete']);self.assertNotIn('proof',result)
        candidate=result['repair_candidates'][name]
        self.assertEqual(candidate['source']['sha256'],digest)
        self.assertEqual(candidate['source']['url'],'https://github.com/rancher/rke2/releases/download/v1.30.4%2Brke2r1/'+name)
        self.assertNotEqual(candidate['rejected']['sha256'],digest)
        self.assertEqual(result['missing'][0]['URLs'],plan[1]['URLs'])

    def test_existing_missing_worker_uses_only_validated_official_candidate(self):
        name,body,digest,text,plan,result=self.fixture();calls=[]
        resolution={'architectures':{'amd64':result,'arm64':{'missing':[]}}}
        with tempfile.TemporaryDirectory()as d:
            receipt,root=offline_sdk.fetch_missing(resolution,{'amd64':plan,'arm64':[]},pathlib.Path(d)/'incoming',opener=lambda r,timeout:(calls.append(r.full_url)or Response(body,r.full_url)))
            self.assertEqual(receipt['files'][0]['sha256'],digest)
            self.assertEqual(calls,[result['repair_candidates'][name]['source']['url']])
            self.assertEqual((root/'blobs/sha256'/digest).read_bytes(),body)
        changed=copy.deepcopy(result);changed['missing'][0]['repair_candidate']['source']['sha256']='0'*64
        with tempfile.TemporaryDirectory()as d,self.assertRaises(ValueError):
            offline_sdk.fetch_missing({'architectures':{'amd64':changed,'arm64':{'missing':[]}}},{'amd64':plan,'arm64':[]},pathlib.Path(d)/'incoming',opener=lambda *a,**k:Response(body,''))

    def test_existing_official_candidate_is_supported_and_unproven_calico_is_rejected(self):
        name,body,digest,text,plan,result=self.fixture()
        plan[1]['URLs'].insert(0,result['repair_candidates'][name]['source']['url'])
        objects={plan[0]['URLs'][0]:text,plan[1]['URLs'][1]:b'bad cloud'}
        resolution=sdk_sources.resolve(plan,'amd64','1'*40,'2'*64,'3'*64,'4'*64,opener=lambda r,timeout:Response(objects[r.full_url],r.full_url))
        self.assertFalse(resolution['complete']);self.assertEqual(resolution['repair_candidates'][name]['source']['sha256'],digest)
        with self.assertRaises(ValueError):sdk_sources.resolve([plan[1]],'amd64','1'*40,'2'*64,'3'*64,'4'*64,opener=lambda r,timeout:Response(b'unknown bytes',r.full_url))

    def test_normal_complete_publishes_actual_bytes_and_preserves_original_plan(self):
        name,body,digest,text,plan,result=self.fixture()
        with tempfile.TemporaryDirectory()as d:
            root=pathlib.Path(d);cache=root/'cas/blobs/sha256';cache.mkdir(parents=True);(cache/digest).write_bytes(body)
            scope=root/'scope';scope.mkdir();tx=object.__new__(server.OfflineSet)
            tx._held=lambda:None;tx.sdk_receipt={'amd64':{name:{'sha256':digest,'bytes':len(body),'upstream_uri':result['repair_candidates'][name]['source']['url']}},'arm64':{}}
            tx.sdk_results={'amd64':result,'arm64':{'missing':[]}};tx.cache=cache.parent.parent;tx.scope=scope
            tx.cnb_value={'snapshot':'a'*16};tx.tag='dev-cnb-'+'a'*16+'-1.1';tx.cnb={'sha256':'3'*64};tx.published={'sha256':'4'*64}
            tx.job={'sdk_plans':{'amd64':plan,'arm64':[]},'architectures':{'amd64':{'local_assets':[{'name':'verify-cnb','sha256':'2'*64}]}},'roi_source_commit':'1'*40}
            accepted={};tx._accept_sdk=lambda arch,p:accepted.update({arch:p})
            def publish(kind,arch,path,proof):
                self.assertEqual(path.read_bytes(),body)
                return {'ok':True,'url':'https://buildpack.rainbond.com/cnb/releases/'+'a'*16+'/packages/'+digest+'/'+name,'sha256':digest,'size':len(body),'authenticated_whole_object_verified':True,'public_whole_object_verified':True,'fixture_only':True}
            tx._publish=publish;tx.complete_sdk();proof=accepted['amd64']
            self.assertEqual(proof['schema_version'],2);self.assertEqual(proof['sdk_plan'],plan)
            self.assertEqual(proof['assets'][-1]['upstream_uri'],plan[0]['URLs'][0])
            calico_repair.validate(proof['repairs'][name],plan[1],actual_checksum_asset=next(r for r in proof['assets']if r['name'].endswith('sha256sum-amd64.txt')))
            self.assertFalse((scope/name).exists())

    def test_repaired_resolve_rejects_bad_mirror_or_forged_upstream(self):
        name,body,digest,text,plan,result=self.fixture();candidate=result['repair_candidates'][name]
        pub={'ok':True,'url':'https://buildpack.rainbond.com/cnb/releases/'+'a'*16+'/packages/'+digest+'/'+name,'sha256':digest,'size':len(body),'authenticated_whole_object_verified':True,'public_whole_object_verified':True,'fixture_only':True}
        repair=calico_repair.published(candidate,plan[1],len(body),pub)
        sources={plan[0]['URLs'][0]:text,pub['url']:body}
        value=sdk_sources.resolve(plan,'amd64','1'*40,'2'*64,'3'*64,'4'*64,repairs={name:repair},opener=lambda r,timeout:Response(sources[r.full_url],r.full_url))
        self.assertTrue(value['complete']);self.assertEqual(value['proof']['schema_version'],2)
        bad=copy.deepcopy(repair);bad['source']['url']=bad['source']['url'].replace('rancher/rke2','other/rke2')
        with self.assertRaises(ValueError):calico_repair.validate(bad,plan[1])
        sources[pub['url']]=b'bad'
        with self.assertRaises(ValueError):sdk_sources.resolve(plan,'amd64','1'*40,'2'*64,'3'*64,'4'*64,repairs={name:repair},opener=lambda r,timeout:Response(sources[r.full_url],r.full_url))

    def test_bootstrap_accepts_explicit_v2_repair_and_rejects_forged_witness(self):
        for tamper in(False,True):
            with self.subTest(tamper=tamper),tempfile.TemporaryDirectory()as d:
                root=pathlib.Path(d).resolve();values=list(bootstrap_fixture.fixture(root))
                name,body,digest,text,plan,result=self.fixture();candidate=result['repair_candidates'][name]
                receipt={'ok':True,'url':'https://buildpack.rainbond.com/cnb/releases/'+'a'*16+'/packages/'+digest+'/'+name,'sha256':digest,'size':len(body),'authenticated_whole_object_verified':True,'public_whole_object_verified':True,'fixture_only':True}
                repair=calico_repair.published(candidate,plan[1],len(body),receipt)
                proof=json.loads(pathlib.Path(values[4][0]['path']).read_bytes());proof['schema_version']=2;proof['repairs']={name:repair}
                for p in proof['sdk_plan']:
                    if p['Name']==name:p.update(URLs=plan[1]['URLs'],SHA256=digest)
                    if p['Name']=='sha256sum-amd64.txt':p.update(URLs=plan[0]['URLs'],SHA256=hashlib.sha256(text).hexdigest())
                for row in proof['assets']:
                    if row['name']=='offline-packages/'+name:row.update(url=receipt['url'],upstream_uri=repair['source']['url'],sha256=digest,bytes=len(body))
                    if row['name']=='offline-packages/sha256sum-amd64.txt':row.update(url=plan[0]['URLs'][0],upstream_uri=plan[0]['URLs'][0],sha256=hashlib.sha256(text).hexdigest(),bytes=len(text))
                if tamper:proof['repairs'][name]['checksum_source']['text']='0'*64+'  '+name+'\n'
                values[4][0]=bootstrap_fixture.write(root,'repaired-sdk-proof.json',proof)
                remote=json.loads(pathlib.Path(values[2]['path']).read_bytes());by_name={r['name']:r for r in proof['assets']}
                for row in remote['assets']:
                    if row['name']in by_name:
                        asset=by_name[row['name']];row.update({k:v for k,v in asset.items()if k!='upstream_uri'},source_proof_sha256=values[4][0]['sha256'])
                values[2]=bootstrap_fixture.write(root,'repaired-remote.json',remote)
                def prepare():return offline_set.prepare(*values[:4],'d'*40,root/'prepared',source_proofs=values[4],original_sdk_plan=proof['sdk_plan'])
                if tamper:
                    with self.assertRaises(ValueError):prepare()
                else:self.assertFalse(prepare()['ready'])

if __name__=='__main__':unittest.main()
