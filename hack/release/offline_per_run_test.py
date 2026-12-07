"""Two releases use unchanged rules and generate real metadata ZIP/ref objects."""
import copy
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

HERE=Path(__file__).resolve().parent
sys.path.append(str(HERE.parent/'cnb-release'))
import online_gate
import offline_inputs
import offline_asset_prepare
import continuation_contract as c
import continuation_contract_test as contract_fixture
import offline_source_rules as rules
import offline_source_request as source
import offline_auto


class Store:
    def __init__(self,root):
        self.root=Path(root);self.archives={};self.artifacts={};self.runs={};self.job_rows={};self.https={};self.pending={};self.next_id=1000
        self.reader=offline_inputs.Resolver(self.root/'reader',{},api=self.api,public=self.public)
    def run(self,id,attempt=1,head='a'*40,status='completed',conclusion='success',path='.github/workflows/release.yml',jobs=()):
        self.runs[id,attempt]={'id':id,'run_attempt':attempt,'head_sha':head,'path':path,'head_branch':'main',
            'event':'workflow_dispatch','status':status,'conclusion':conclusion,'repository':{'full_name':'goodrain/rainbond'}}
        self.job_rows[id,attempt]=list(jobs)
    def add(self,name,files,run=900,attempt=1):
        self.next_id+=1;id=self.next_id;stream=io.BytesIO()
        with zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_STORED)as archive:
            for file,body in files.items():archive.writestr(file,body)
        raw=stream.getvalue();self.archives[id]=raw
        self.artifacts[id]={'id':id,'name':name,'expired':False,'size_in_bytes':len(raw),'digest':'sha256:'+rules.sha(raw),
            'workflow_run':{'id':run,'head_sha':self.runs[run,attempt]['head_sha']}}
        return {file:{'kind':'github_artifact','repository':'goodrain/rainbond','run_id':run,'attempt':attempt,
            'artifact_id':id,'name':name,'file':file,'sha256':rules.sha(body),'size':len(body)}for file,body in files.items()}
    def api(self,path):
        path=path.lstrip('/')
        if '/actions/artifacts/'in path:
            id=int(path.split('/actions/artifacts/')[1].split('/')[0])
            return {'redirect':'https://fixture.blob.core.windows.net/'+str(id)}if path.endswith('/zip')else self.artifacts[id]
        if'/actions/artifacts?'in path:return {'artifacts':list(self.artifacts.values())}
        if '/actions/runs/'in path:
            tail=path.split('/actions/runs/')[1];run=int(tail.split('/')[0])
            if '/artifacts?'in tail:return {'artifacts':[a for a in self.artifacts.values()if a['workflow_run']['id']==run]}
            if tail.endswith('/pending_deployments'):return self.pending.get(run,[])
            attempt=int(tail.split('/attempts/')[1].split('/')[0])if'/attempts/'in tail else max(a for r,a in self.runs if r==run)
            return {'jobs':copy.deepcopy(self.job_rows[run,attempt])}if'/jobs?'in tail else copy.deepcopy(self.runs[run,attempt])
        raise AssertionError('unexpected fixture read')
    def public(self,url,limit):
        if url in self.https:return self.https[url]
        return self.archives[int(url.rsplit('/',1)[1])]


def sdk_catalog(root,store):
    catalog=Path(root)/'catalog';catalog.mkdir();old={'snapshot':'0'*16,'dependency_mirror':'https://buildpack.rainbond.com/cnb/releases/'+'0'*16+'/dependencies','artifacts':[]}
    bodies={}
    for arch in('amd64','arm64'):
        for version in('18','20','24'):
            path='node/'+version+'/linux-'+arch+'.tar.gz';body=('original SDK '+version+' '+arch).encode();bodies[path]=body
            old['artifacts'].append({'id':'node','version':version,'path':path,'uri':'https://nodejs.org/fixture/'+path,
                'buildpack':'node-engine@old','architectures':[arch],'sha256':rules.sha(body)})
    raw=rules.canonical(old);checksum=rules.sha(raw);(catalog/(checksum+'.json')).write_bytes(raw)
    jobs=[]
    for i,arch in enumerate(('amd64','arm64'),1):
        stream=io.BytesIO()
        with tarfile.open(fileobj=stream,mode='w:gz')as archive:
            for name,body in [('manifest.json',raw),*[(p,b)for p,b in bodies.items()if arch in p]]:
                member=tarfile.TarInfo(name);member.size=len(body);archive.addfile(member,io.BytesIO(body))
        package=stream.getvalue();part={'base_manifest_sha256':checksum,'artifacts':[copy.deepcopy(v)for v in old['artifacts']if arch in v['architectures']],
            'package':{'kind':'dependencies','architecture':arch,'name':'cnb-packages-'+arch+'.tar.gz','sha256':rules.sha(package),'size':len(package),
                'url':old['dependency_mirror'].removesuffix('/dependencies')+'/packages/'+rules.sha(package)+'/cnb-packages-'+arch+'.tar.gz'}}
        proof={'complete':True,'architecture':arch,'snapshot':old['snapshot'],'base_manifest_sha256':checksum,
            'resources':[{'path':v['path'],'bytes':len(bodies[v['path']]),'sha256':v['sha256'],'verified':True}for v in part['artifacts']]}
        part_raw=(json.dumps(part,sort_keys=True,indent=2)+'\n').encode();proof_raw=(json.dumps(proof,sort_keys=True,indent=2)+'\n').encode()
        job=600+i;jobs.append({'id':job,'run_id':600,'run_attempt':1,'status':'completed','conclusion':'success','name':'sdk-'+arch})
        envelope={'part':part,'proof':proof,'source':{'repository':'goodrain/rainbond','source_run':600,'source_attempt':1,
            'source_sha':'b'*40,'job':job,'part_sha256':rules.sha(part_raw),'proof_sha256':rules.sha(proof_raw)}}
        (catalog/('candidate-'+arch+'.json')).write_text(json.dumps(envelope))
    store.run(600,head='b'*40,conclusion='failure',jobs=jobs)
    active=[copy.deepcopy(row)for row in old['artifacts']if row['version']=='24']
    for row in active:row['buildpack']='node-engine@new';row['size']=len(bodies[row['path']])
    return catalog,active


def round_input(number,store,active):
    release='v6.11.'+str(number)+'-release';snapshot=str(number)*16
    lock=rules.canonical({'release':release,'snapshot':snapshot,'go_version':'1.25.0'})
    online=rules.canonical({'release':release,'snapshot':snapshot,'lock_sha256':rules.sha(lock),'packages':[],
        'dependency_mirror':'https://buildpack.rainbond.com/cnb/releases/'+snapshot+'/dependencies','artifacts':active,
        'smoke_architectures':['amd64','arm64'],'buildkit_smoke':{a:{'fixture_round':number,'architecture':a}for a in online_gate.ARCHES}})
    source_id=700+number;head=str(number)*40
    state={'repository':'goodrain/rainbond','id':str(number)*64,'version':release,
        'candidate':{'manifest_sha256':rules.sha(online),'producer':{'id':str(source_id),'attempt':1,'source':head}},'lock':{'sha256':rules.sha(lock)}}
    jobs=[{'id':source_id*10+i,'run_id':source_id,'run_attempt':1,'status':'completed','conclusion':'success',
        'name':'prepare / smoke-'+arch+' / smoke','steps':[{'name':s,'status':'completed','conclusion':'success'}for s in online_gate.REQUIRED_STEPS]}
        for i,arch in enumerate(online_gate.ARCHES,1)]
    store.run(source_id,head=head,jobs=jobs)
    build,records=online_gate.capture(state,{'manifest.json':online,'lock.json':lock},lambda method,path:store.api(path),verify=lambda value:True)
    record_ref=store.add('native-api-'+str(number),{'records.json':online_gate.canonical(records)})['records.json']
    value=online_gate.make_gate(build,record_ref)
    refs=store.add('online-gate-'+str(number),{'gate.json':online_gate.canonical(value),'online.json':online,'lock.json':lock})
    template=contract_fixture.ContractTests().request();producer={k:template[k]for k in('mode','intent','platform','online_manifest','lock','online_gates')}
    producer.update(mode='production',intent={'release':release,'snapshot':snapshot,'platform_tag':release},
        online_manifest=refs['online.json'],lock=refs['lock.json'],online_gates=refs['gate.json'])
    platform_id=800+number
    producer['platform']['producer'].update(run_id=platform_id,attempt=1,source_sha='e'*40)
    producer['platform']['native_jobs']={key:platform_id*100+i for i,key in enumerate(producer['platform']['native_jobs'],1)}
    native=[{'id':id,'run_id':platform_id,'run_attempt':1,'status':'completed','conclusion':'success'}for id in producer['platform']['native_jobs'].values()]
    store.run(platform_id,head='e'*40,jobs=native)
    generated=store.add('platform-source-'+str(number),{'provenance.json':canonical_fixture({'fixture_only':True,'producer':producer['platform']['producer']}),
        'records.json':canonical_fixture({'run':store.runs[platform_id,1],'jobs':native})},run=platform_id)
    producer['platform']['provenance']=generated['provenance.json'];producer['platform']['producer_records']=generated['records.json']
    return producer,refs,build,records


def canonical_fixture(value):return rules.canonical(value)


class PerRunSourceTests(unittest.TestCase):
    def test_normal_capture_routes_private_roi_and_public_compressor_through_their_own_read_credentials(self):
        raw=b'DefaultRKE2Version = "v1.31.6+rke2r1"\n';seen=[]
        env={'GITHUB_REPOSITORY':'goodrain/rainbond','ROI_REPO':'approved/private-roi','GH_TOKEN':'current-fixture',
            'CROSS_REPO_RELEASE_TOKEN':'cross-fixture','TOSUTIL_URL':'https://fixture.volces.com/linux/tosutil','TOSUTIL_SHA256':'c'*64}
        def open_request(request,**kwargs):
            seen.append((request.full_url,request.get_header('Authorization')))
            if '/contents/' in request.full_url:
                value={'type':'file','encoding':'base64','size':len(raw),'content':base64.b64encode(raw).decode()}
            else:value={'sha':('a' if '/approved/private-roi/' in request.full_url else 'b')*40}
            return io.BytesIO(json.dumps(value).encode())
        with tempfile.TemporaryDirectory()as directory,patch.object(offline_inputs,'build_opener',return_value=SimpleNamespace(open=open_request)):
            resolver=offline_inputs.Resolver(directory,env)
            captured=rules.capture(lambda path:resolver.api('/'+path),environment=env)
        self.assertEqual(captured['roi_source'],{'repository':'approved/private-roi','commit':'a'*40,'existing_assets':None})
        self.assertEqual([authorization for _,authorization in seen],['Bearer cross-fixture','Bearer current-fixture','Bearer cross-fixture'])

    def test_original_roi_version_is_read_from_the_authenticated_fixed_commit_api(self):
        raw=b'DefaultRKE2Version = "v1.31.6+rke2r1"\n';seen=[]
        def api(path):
            seen.append(path)
            if '/contents/' in path:
                return {'type':'file','encoding':'base64','size':len(raw),'content':base64.b64encode(raw).decode()}
            return {'sha':('a' if '/goodrain/roi/' in path else 'b')*40}
        value=rules.capture(api,environment={'TOSUTIL_URL':'https://fixture.volces.com/linux/tosutil','TOSUTIL_SHA256':'c'*64})
        self.assertEqual(value['roi_source']['commit'],'a'*40)
        self.assertEqual(value['selection']['rke2_version'],'v1.31.6+rke2r1')
        self.assertIn('repos/goodrain/roi/contents/pkg/version/version.go?ref='+'a'*40,seen)

    def fixed(self):
        return rules.capture(lambda path:{'sha':('c'if'/zstd/'in path else'd')*40},
            read=lambda *args:b'const (\n DefaultRKE2Version = "v1.30.4+rke2r1"\n)\n',
            environment={'ROI_REPO':'goodrain/roi','TOSUTIL_URL':'https://fixture.volces.com/linux/tosutil','TOSUTIL_SHA256':'f'*64})
    def test_two_different_releases_generate_new_gate_chart_selection_refs_with_unchanged_rules(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();store=Store(root);store.run(900,path='.github/workflows/release-publish.yml',status='in_progress',conclusion=None)
            catalog,active=sdk_catalog(root,store);fixed=self.fixed();fixed_before=copy.deepcopy(fixed);results=[]
            chart=root/'chart.tgz'
            for number in(1,2):
                producer,refs,build,records=round_input(number,store,active)
                with tarfile.open(chart,'w:gz')as archive:
                    raw=('name: rainbond\nversion: '+producer['intent']['release'].removeprefix('v').removesuffix('-release')+'\n').encode()
                    row=tarfile.TarInfo('rainbond/Chart.yaml');row.size=len(raw);archive.addfile(row,io.BytesIO(raw))
                binding={'schema_version':1,'kind':'rainbond-release-offline-bindings','mode':producer['mode'],'intent':producer['intent'],
                    'online_manifest_sha256':producer['online_manifest']['sha256'],'lock_sha256':producer['lock']['sha256'],
                    'online_gate_ref':producer['online_gates'],'producer':producer['platform']['producer'],
                    'native_jobs':producer['platform']['native_jobs'],'fixed_sources':fixed,
                    'chart_origin':{'kind':'git','repository':'https://github.com/goodrain/rainbond-chart','commit':'e'*40}}
                work=root/('round-'+str(number));metadata=source.materials(producer,binding,chart,work,
                    resolver=store.reader,repository='goodrain/rainbond',catalog=catalog)
                files={p.name:p.read_bytes()for p in work.glob('*')if p.is_file()}
                actual=store.add('source-inputs-'+str(number),files);one=actual['chart.tgz']
                env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'900','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40}
                generated=source.bind(work,one['artifact_id'],one['name'],env,lambda method,path:store.api(path))
                assembled,raw=offline_auto.source_request(producer,generated,offline_asset_prepare,store.reader)
                self.assertEqual(set(generated['base_inputs']['cnb_parts']),{'dependencies-amd64','dependencies-arm64'})
                for entry in generated['base_inputs']['cnb_parts'].values():
                    self.assertIn('resource_proof',entry);original=json.loads(store.reader.read(entry['producer_records']))
                    self.assertEqual(original['run']['conclusion'],'failure')
                    self.assertEqual(len(json.loads(store.reader.read(entry['resource_proof']))['resources']),3)
                self.assertEqual(assembled['base_inputs']['online_gates'],producer['online_gates'])
                self.assertEqual(json.loads((work/'selection.json').read_bytes())['rainbond_version'],producer['intent']['release'])
                results.append((producer,generated,raw));self.assertEqual(fixed,fixed_before)
            self.assertNotEqual(results[0][2],results[1][2])
            self.assertNotEqual(results[0][0]['online_gates'],results[1][0]['online_gates'])
            self.assertNotEqual(results[0][1]['cluster_config']['sha256'],results[1][1]['cluster_config']['sha256'])
            crossed=copy.deepcopy(results[1][1]);crossed['base_inputs']['online_gates']=results[0][0]['online_gates']
            with self.assertRaises(ValueError):offline_auto.source_request(results[1][0],crossed,offline_asset_prepare,store.reader)
    def test_stable_rules_reject_release_specific_refs(self):
        value,_=rules.load_rules();value['online_gates']={}
        with tempfile.TemporaryDirectory()as d:
            path=Path(d)/'rules.json';path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):rules.load_rules(path)
    def test_missing_lengths_and_new_payload_do_not_claim_old_SDK_coverage(self):
        from offline_sdk_candidates import discover
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();store=Store(root);catalog,active=sdk_catalog(root,store)
            for file in catalog.glob('candidate-*.json'):
                value=json.loads(file.read_bytes());value['proof']['resources'][0].pop('bytes')
                value['source']['proof_sha256']=rules.sha((json.dumps(value['proof'],sort_keys=True,indent=2)+'\n').encode())
                file.write_text(json.dumps(value))
            selected,audit=discover(rules.canonical({'artifacts':active}),root,'goodrain/rainbond',store.reader,catalog)
            self.assertEqual(selected,{})
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();store=Store(root);catalog,active=sdk_catalog(root,store)
            row=copy.deepcopy(active[0]);row.update(path='npm/new-payload.tgz',uri='https://example.org/new-payload.tgz',sha256='f'*64,architectures=['amd64','arm64']);active.append(row)
            selected,audit=discover(rules.canonical({'artifacts':active}),root,'goodrain/rainbond',store.reader,catalog)
            self.assertEqual(selected,{})
            self.assertTrue(any(v.get('coverage',{}).get('missing_paths')for v in audit))

    def test_new_completed_SDK_metadata_is_automatically_reused_by_the_next_round(self):
        from offline_sdk_candidates import discover
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();store=Store(root);catalog,active=sdk_catalog(root,store)
            seed_hashes={p.name:rules.sha(p.read_bytes())for p in catalog.iterdir()}
            new=copy.deepcopy(active)
            for arch in('amd64','arm64'):
                body=('new npm payload '+arch).encode();new.append({'id':'npm-payload','version':'1','path':'npm/'+arch+'/payload.tgz',
                    'uri':'https://example.org/npm/'+arch+'/payload.tgz','architectures':[arch],'buildpack':'npm@new',
                    'sha256':rules.sha(body),'size':len(body)})
            origin={'release':'v6.11.1-release','snapshot':'3'*16,'dependency_mirror':'https://buildpack.rainbond.com/cnb/releases/'+'3'*16+'/dependencies','artifacts':new}
            origin_raw=rules.canonical(origin);files={'files/'+rules.sha(origin_raw):origin_raw};parts={};originals={}
            for arch in('amd64','arm64'):
                rows=[copy.deepcopy(v)for v in new if arch in v['architectures']]
                package_stream=io.BytesIO()
                with tarfile.open(fileobj=package_stream,mode='w:gz')as archive:
                    for name,body in [('manifest.json',origin_raw),*[(v['path'],('new npm payload '+arch if v['id']=='npm-payload'else'original SDK 24 '+arch).encode())for v in rows]]:
                        member=tarfile.TarInfo(name);member.size=len(body);archive.addfile(member,io.BytesIO(body))
                package_body=package_stream.getvalue()
                part={'base_manifest_sha256':rules.sha(origin_raw),'artifacts':rows,'package':{'kind':'dependencies','architecture':arch,
                    'name':'cnb-packages-'+arch+'.tar.gz','sha256':rules.sha(package_body),'size':len(package_body),
                    'url':origin['dependency_mirror'].removesuffix('/dependencies')+'/packages/'+rules.sha(package_body)+'/cnb-packages-'+arch+'.tar.gz'}}
                objects=[]
                for row in rows:
                    url=origin['dependency_mirror']+'/'+row['path'];objects.append({'artifact':row,'sha256':row['sha256'],
                        'bytes':row['size'],'url':url,'verification':{'ok':True,'sha256':row['sha256'],'size':row['size'],
                        'url':url,'authenticated_whole_object_verified':True,'public_whole_object_verified':True}})
                resource={'schema_version':1,'release':origin['release'],'purpose':'verified_raw_resource_catalog','complete':True,'ready':False,
                    'architecture':arch,'snapshot':origin['snapshot'],'base_manifest_sha256':rules.sha(origin_raw),
                    'base_manifest_payload':base64.b64encode(origin_raw).decode(),'objects':objects}
                resource_raw=rules.canonical(resource);url=origin['dependency_mirror'].removesuffix('/dependencies')+'/resources/'+rules.sha(resource_raw)+'/raw-resources.json'
                store.https[url]=resource_raw
                part['raw_resource_receipt']={'url':url,'sha256':rules.sha(resource_raw),'size':len(resource_raw),'architecture':arch}
                raw=rules.canonical(part);files['files/'+rules.sha(raw)]=raw;originals[arch]=copy.deepcopy(part)
                parts['dependencies-'+arch]={'part':{'sha256':rules.sha(raw),'size':len(raw)},
                    'source_manifest':{'sha256':rules.sha(origin_raw),'size':len(origin_raw)}}
            state={'producing_context':{'repository':'goodrain/rainbond','run_id':650,'attempt':1,'source_sha':'c'*40},'new_parts':parts}
            files['bundle.json']=rules.canonical(state)
            store.run(650,head='c'*40,conclusion='failure',path='.github/workflows/release-publish.yml',
                jobs=[{'id':651,'run_id':650,'run_attempt':1,'name':'offline-continuation / offline-produce','status':'completed','conclusion':'success'},
                      {'id':652,'run_id':650,'run_attempt':1,'name':'offline-archive','status':'completed','conclusion':'failure'}])
            store.add('cnb-offline-produced-650.1',files,run=650)
            next_round=copy.deepcopy(origin);next_round['snapshot']='4'*16
            for row in next_round['artifacts']:row['buildpack']+='-metadata-only'
            selected,audit=discover(rules.canonical(next_round),root,'goodrain/rainbond',store.reader,catalog)
            self.assertEqual(set(selected),{'dependencies-amd64','dependencies-arm64'})
            for arch in('amd64','arm64'):
                entry=selected['dependencies-'+arch]
                self.assertEqual(entry['producer']['run_id'],650)
                self.assertEqual(json.loads((root/entry['part']['file']).read_bytes()),originals[arch])
                self.assertEqual(json.loads((root/entry['producer_records']['file']).read_bytes())['run']['conclusion'],'failure')
                self.assertEqual(json.loads((root/entry['resource_proof']['file']).read_bytes())['purpose'],'verified_raw_resource_catalog')
            self.assertEqual({p.name:rules.sha(p.read_bytes())for p in catalog.iterdir()},seed_hashes)


if __name__=='__main__':unittest.main()
