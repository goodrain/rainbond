import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import platform_runtime_security as gate


class PlatformSecurityTests(unittest.TestCase):
    def fixture(self):
        objects={};metadata={}
        def put(value):
            body=gate.evidence.canonical(value);digest='sha256:'+gate.evidence.sha(body);objects[digest]=body
            metadata[digest[7:]]={'kind':'https','url':'https://buildpack.rainbond.com/proof/'+digest[7:],'sha256':digest[7:],'size':len(body)};return digest
        images={};refs=[]
        for role in set(gate.ROLES.values()):
            children={};configs={};rows=[];prefix='docker.io/rainbond/'+role+':v6.13.0-release'
            for arch in gate.ARCHES:
                config=put({'os':'linux','architecture':arch,'rootfs':{'diff_ids':[]}})
                native=put({'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json','config':{'digest':config,'size':len(objects[config])},'layers':[]})
                rows.append({'digest':native,'size':len(objects[native]),'platform':{'os':'linux','architecture':arch}});children[arch]=prefix+'@'+native;configs[arch]=config
            index=put({'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json','manifests':rows});image=prefix+'@'+index
            images[role]={'image':image,'children':children,'configs':configs,'source_commit':'a'*40};refs.append({'role':role,'reference':image,'alias_of':None})
            if role!='rainbond-ui':refs.append({'role':role,'reference':'registry.cn-hangzhou.aliyuncs.com/goodrain/'+role+':v6.13.0-release@'+index,'alias_of':image})
        proof={'tag':'v6.13.0-release','images':images,'registry_refs':refs,'metadata':metadata,
            'producer':{'repository':'goodrain/rainbond','run_id':500,'attempt':1,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'},
            'source_origins':{name:{'kind':'git','repository':'https://github.com/goodrain/'+name,'commit':'a'*40}for name in gate.upgrade_release_gate.REPOSITORIES}}
        class Reader:
            def read(self,ref):return objects['sha256:'+ref['sha256']]
            def put(self,value):return put(value)
        targets=gate.subjects(proof,Reader());raws={}
        def raw(value,name):
            body=gate.evidence.canonical(value);raws[name]=body;return {'file':name,'sha256':gate.evidence.sha(body),'size':len(body)}
        result=[]
        for i,target in enumerate(targets):
            image={'SchemaVersion':2,'ArtifactType':'container_image','Metadata':{'ImageID':target['config_digest'],'ImageConfig':{'os':'linux','architecture':target['architecture']}},
                   'Results':[{'Class':'os-pkgs','Type':'alpine','Packages':[{'Name':'openssl','Version':'3.3.7-r0'}],'Vulnerabilities':[]}]}
            physical={'SchemaVersion':2,'ArtifactType':'filesystem','Results':image['Results']}
            info={'version':'1.27.4','packages':[{'name':'stdlib','version':'1.27.4'}],'settings':{'GOOS':'linux','GOARCH':target['architecture']},'raw_buildinfo_sha256':'7'*64}
            go_raw={'SchemaVersion':2,'ArtifactType':'filesystem','Results':[{'Type':'gobinary','Class':'lang-pkgs','Packages':[{'Name':'stdlib','Version':'v1.27.4'}],'Vulnerabilities':[]}]}
            result.append({'subject':target,'merged_tree_sha256':'b'*64,'physical_file_count':5,'OS_databases':[{'path':'lib/apk/db/installed','sha256':'c'*64}],
                'OS_packages':[{'name':'openssl','version':'3.3.7-r0'}],'python_packages':[],'node_packages':[],'go_binaries':[{'path':'run/binary','original_sha256':'d'*64,'unpacked_sha256':'e'*64,'buildinfo':info,'scan':raw(go_raw,str(i)+'-go.json')}],
                'raw':{'image':raw(image,str(i)+'-image.json'),'physical-rootfs':raw(physical,str(i)+'-rootfs.json')},'issues':[],'ready':True})
        tools=json.loads(Path(gate.__file__).with_name('platform-scan-tools.json').read_text())
        value={'schema_version':1,'kind':'rainbond-platform-runtime-security','version':proof['tag'],'producer':proof['producer'],'producer_file_sha256':'f'*64,
               'source_commits':gate.upgrade_release_gate.source_commits(proof),'tools':{name:{'archive_sha256':tools[name]['sha256'],'version':tools[name]['version'],'binary_sha256':'2'*64}for name in ('trivy','upx')},
               'database':{'schema':2,'sha256':'1'*64,'metadata_sha256':'3'*64,'updated_at':'2026-12-07T00:00:00Z'},'subjects':result,'ready':True}
        value['tools'].update(go={'version':'1.27.4','binary_sha256':'4'*64},crane={'version':'v0.22.1','binary_sha256':'5'*64})
        return proof,Reader(),value,raws

    def test_all16_actual_graph_subjects_and_byte_equivalent_aliases_are_required(self):
        proof,reader,value,raws=self.fixture();self.assertEqual(len(gate.subjects(proof,reader)),16);self.assertTrue(gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__))
        proof['images']['rbd-api']['configs']['arm64']='sha256:'+'9'*64
        with self.assertRaises(ValueError):gate.subjects(proof,reader)

    def test_wrong_source_producer_arch_or_missing_subject_blocks(self):
        proof,_,original,raws=self.fixture()
        for mutate in [lambda x:x['subjects'].pop(),lambda x:x.update(producer_file_sha256='0'*64),lambda x:x['source_commits'].update({'rainbond':'9'*40}),lambda x:x['subjects'][0]['subject'].update(architecture='other'),lambda x:x['subjects'][0]['OS_packages'].clear(),lambda x:x['subjects'][0]['go_binaries'][0]['buildinfo']['packages'].clear()]:
            value=copy.deepcopy(original);mutate(value)
            with self.assertRaises((ValueError,KeyError)):gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__)

    def test_registry_alias_cannot_reuse_primary_when_native_layer_bytes_change(self):
        proof,reader,_,_=self.fixture();alias=next(r for r in proof['registry_refs']if r['role']=='rbd-api'and r['alias_of'])
        index=json.loads(reader.read(proof['metadata'][alias['reference'].rsplit(':',1)[1]]));row=index['manifests'][0]
        native=json.loads(reader.read(proof['metadata'][row['digest'][7:]]));native['layers']=[{'digest':'sha256:'+'9'*64,'size':1}]
        new=reader.put(native);row.update(digest=new,size=len(gate.evidence.canonical(native)));alias['reference']=alias['reference'].rsplit('@',1)[0]+'@'+reader.put(index)
        with self.assertRaises(ValueError):gate.subjects(proof,reader)

    def test_raw_hash_high_or_go_coverage_tampering_cannot_be_blessed_by_ready_true(self):
        proof,_,value,raws=self.fixture();ref=value['subjects'][0]['go_binaries'][0]['scan'];original=raws[ref['file']];raws[ref['file']]=b'{}'
        with self.assertRaises(ValueError):gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__)
        for severity in ['HIGH','CRITICAL']:
            body=json.loads(original);body['Results'][0]['Vulnerabilities']=[{'VulnerabilityID':'CVE-unassessed','Severity':severity}];data=gate.evidence.canonical(body);raws[ref['file']]=data;ref.update(sha256=gate.evidence.sha(data),size=len(data))
            with self.assertRaises(ValueError):gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__)
        body=json.loads(original);body['Results'][0]['Packages']=[];data=gate.evidence.canonical(body);raws[ref['file']]=data;ref.update(sha256=gate.evidence.sha(data),size=len(data))
        with self.assertRaises(ValueError):gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__)

    def test_known_operator_advisory_is_not_a_subjectless_waiver(self):
        for advisory in ['CVE-2026-41567','CVE-2026-42306']:
            self.assertTrue(gate.evidence.problems({'SchemaVersion':2,'Results':[{'Target':'manager','Class':'lang-pkgs','Type':'gobinary','Vulnerabilities':[{'PkgName':'github.com/docker/docker','InstalledVersion':'v23.0.15','VulnerabilityID':advisory,'Severity':'HIGH'}]}]}))

    def test_current_in_progress_parent_requires_all_native_jobs_and_exact_proof_source(self):
        from upgrade_release_gate_test import UpgradeGateTests
        with tempfile.TemporaryDirectory()as directory:
            proof,_,identity,reference,env,store,encoded=UpgradeGateTests().producer_fixture(directory);env['TAG']='v6.13.0-release'
            self.assertNotIn('file_ref',reference)
            self.assertEqual(json.loads(store.reader.read(reference['offline_inputs']['platform']['provenance'])),proof)
            self.assertEqual(gate.current_producer(encoded,env,store.reader)[2],identity);store.job_rows[500,1][0]['conclusion']='failure'
            with self.assertRaises(ValueError):gate.current_producer(encoded,env,store.reader)

    # capability_id: rainbond.release.platform-runtime-security
    def test_synthetic_top_level_file_ref_cannot_replace_actual_producer_provenance(self):
        from release_build_proof import encode
        from upgrade_release_gate_test import UpgradeGateTests
        with tempfile.TemporaryDirectory()as directory:
            _,_,_,reference,env,store,_=UpgradeGateTests().producer_fixture(directory);env['TAG']='v6.13.0-release'
            reference['file_ref']=reference['offline_inputs']['platform'].pop('provenance')
            with self.assertRaises(ValueError):gate.current_producer(encode(reference),env,store.reader)

    def test_nested_provenance_cannot_rebind_the_original_producer_file(self):
        from release_build_proof import encode
        from upgrade_release_gate_test import UpgradeGateTests
        for key,value in [('artifact_id',999),('name','another-artifact'),('sha256','f'*64),
                          ('file','other.json'),('run_id',501),('attempt',2)]:
            with self.subTest(key=key),tempfile.TemporaryDirectory()as directory:
                _,_,_,reference,env,store,_=UpgradeGateTests().producer_fixture(directory);env['TAG']='v6.13.0-release'
                reference['offline_inputs']['platform']['provenance'][key]=value
                with self.assertRaises(ValueError):gate.current_producer(encode(reference),env,store.reader)

    def test_actual_scan_job_and_artifact_are_rechecked_before_publication(self):
        from offline_per_run_test import Store
        proof,_,value,raws=self.fixture();reference={'file_sha256':'f'*64}
        with tempfile.TemporaryDirectory()as directory:
            store=Store(directory);store.run(500,jobs=[{'id':90,'name':'images','run_id':500,'run_attempt':1,'head_sha':'a'*40,'status':'completed','conclusion':'success'}]);store.add('platform-runtime-security-500.1',{'platform-security.json':gate.evidence.canonical(value),**raws},run=500)
            with patch.object(gate,'subjects',return_value=[row['subject']for row in value['subjects']]):
                self.assertEqual(gate.verify_publication(reference,proof,store.reader)['file'],'platform-security.json');store.job_rows[500,1][0]['conclusion']='failure'
                with self.assertRaises(ValueError):gate.verify_publication(reference,proof,store.reader)

    def test_formal_producer_consumer_cannot_export_acceptance_when_platform_gate_fails(self):
        import release_build_proof as producer
        from upgrade_release_gate_test import UpgradeGateTests
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);proof,_,_,_,_,store,encoded=UpgradeGateTests().producer_fixture(root/'store');store.run(500,jobs=store.job_rows[500,1])
            def api(path):
                if '/git/ref/tags/'in path:return {'object':{'type':'commit','sha':proof['source_origins']['rainbond']['commit']}}
                return store.api('/'+path)
            def command(argv):
                if argv[0]=='crane':return ('sha256:'+'a'*64).encode()
                (Path(argv[argv.index('--dir')+1])/'release-provenance.json').write_bytes(gate.evidence.canonical(proof));return b''
            with patch.object(gate,'verify_publication',side_effect=ValueError('unassessed HIGH')):
                with self.assertRaises(ValueError):producer.fetch_reference(encoded,'v6.13.0-release',root/'blocked',api,command,resolver=store.reader)
            self.assertFalse((root/'blocked/release-provenance.json').exists())


if __name__=='__main__':unittest.main()
