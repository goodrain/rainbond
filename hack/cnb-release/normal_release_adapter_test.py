import copy
import hashlib
import json
import unittest

import continuation_contract as c
import continuation_contract_test as fixtures
import normal_release_adapter as a


class AdapterTests(unittest.TestCase):
    def fixture(self):
        helper=fixtures.ContractTests();request=helper.request();request['mode']='production'
        request['intent']['platform_tag']=request['intent']['release']
        objects={};metadata={};parts={}
        def put(value,oci=False):
            raw=json.dumps(value,sort_keys=True,separators=(',',':')).encode();digest=hashlib.sha256(raw).hexdigest()
            ref=dict(kind='https',url='https://buildpack.rainbond.com/'+digest+'.json',sha256=digest,size=len(raw))
            objects[digest]=raw
            if oci:metadata[digest]=ref
            return ref
        origins={name:dict(kind='git',repository='https://github.com/goodrain/'+name,commit=(hex(i+1)[2:]*40)[:40])
                 for i,name in enumerate(('rainbond','rainbond-console','rainbond-ui','rainbond-operator','rainbond-chart'))}
        producer=request['platform']['producer'];native_jobs=request['platform']['native_jobs']
        origin=dict(provider='gitee',url='https://gitee.com/example/sdk/repository/archive/main.zip',archive_sha256='d'*64,size=1234,origin_commit=None)
        capture=put(dict(schema_version=1,kind='source-archive-capture',producer=producer,job_id=native_jobs['rainbond/amd64'],origin=origin))
        origins['console-sdk']=dict(kind='archive',capture=capture,**origin)
        images={};refs=[]
        for role in sorted(c.ROLES):
            children={};configs={};descriptors=[]
            for arch in c.ARCHES:
                config=put(dict(os='linux',architecture=arch,role=role),True)
                configdesc=dict(mediaType=a.CONFIG,digest='sha256:'+config['sha256'],size=config['size'])
                manifest=put(dict(schemaVersion=2,mediaType=a.MANIFEST,config=configdesc,layers=[]),True)
                child='sha256:'+manifest['sha256'];configs[arch]='sha256:'+config['sha256']
                tag='docker.io/rainbond/'+role+':'+request['intent']['platform_tag']
                children[arch]=tag+'@'+child
                descriptors.append(dict(mediaType=a.MANIFEST,digest=child,size=manifest['size'],platform=dict(os='linux',architecture=arch)))
                owner=a.OWNERS[role]
                part=dict(schema_version=1,kind='rainbond-platform-native-part',role=role,architecture=arch,
                    producer=producer,job_id=native_jobs[role+'/'+arch],checkout=origins[owner],
                    original_dockerfile_sha256='e'*64,actual_dockerfile_sha256='f'*64,
                    buildx_digest=child,cnb_manifest_sha256=request['online_manifest']['sha256'],lock_sha256=request['lock']['sha256'],console_inputs=None)
                parts[role+'/'+arch]=part
            index=put(dict(schemaVersion=2,mediaType=a.INDEX,manifests=descriptors),True)
            images[role]=dict(image=tag+'@sha256:'+index['sha256'],children=children,configs=configs,source_commit=origins[a.OWNERS[role]]['commit'])
            refs.append(dict(role=role,reference=images[role]['image'],alias_of=None))
            if role!='rainbond-ui':refs.append(dict(role=role,reference=images[role]['image'].replace('docker.io/rainbond/','registry.cn-hangzhou.aliyuncs.com/goodrain/'),alias_of=images[role]['image']))
        native_parts={}
        for key,part in parts.items():
            if part['role']=='rainbond':
                part['console_inputs']=dict(ui_image=images['rainbond-ui']['children'][part['architecture']],chart_origin=origins['rainbond-chart'],sdk_origin=origins['console-sdk'])
            native_parts[key]=put(part)
        records=helper.records(producer,native_jobs)
        request['platform']['producer_records']=put(records)
        published=dict(schema_version=2,kind='rainbond-normal-release-platform-producer',test_only=False,
            tag=request['intent']['platform_tag'],cnb_snapshot=request['intent']['snapshot'],
            cnb_manifest_sha256=request['online_manifest']['sha256'],lock_sha256=request['lock']['sha256'],
            producer=producer,source_origins=origins,images=images,registry_refs=refs,native_parts=native_parts,metadata=metadata)
        request['platform']['provenance']=put(published)
        def read(ref):return objects[ref['sha256']]
        return request,published,objects,put,read

    def test_eight_roles_fifteen_refs_sixteen_actual_jobs_original_bytes_preserved(self):
        req,pub,objects,put,read=self.fixture();before=copy.deepcopy(objects)
        result=a.normal_release_v2(objects[req['platform']['provenance']['sha256']],req,read)
        self.assertEqual(len(result['images']),8);self.assertEqual(result['registry_ref_count'],15)
        self.assertEqual(result['native_part_count'],16);self.assertFalse(result['test_only'])
        self.assertEqual(result['original_parent_status'],'in_progress');self.assertIsNone(result['original_parent_conclusion'])
        self.assertEqual(objects,before)

    def test_reject_missing_alias_invalid_child_config_and_relabelled_mode(self):
        for case in ('alias','config','part','mode','console','capture'):
            with self.subTest(case=case):
                req,pub,objects,put,read=self.fixture()
                if case=='alias':pub['registry_refs'].pop()
                elif case=='config':pub['images']['rainbond']['configs']['arm64']=pub['images']['rainbond']['configs']['amd64']
                elif case=='mode':pub['test_only']=True
                elif case=='capture':
                    capture=json.loads(read(pub['source_origins']['console-sdk']['capture']));capture['origin']['archive_sha256']='0'*64
                    pub['source_origins']['console-sdk']['capture']=put(capture)
                else:
                    part=json.loads(read(pub['native_parts']['rainbond/arm64']))
                    if case=='part':part['job_id']=1
                    else:part['console_inputs']['sdk_origin']['provider']='github'
                    pub['native_parts']['rainbond/arm64']=put(part)
                req['platform']['provenance']=put(pub)
                with self.assertRaises(ValueError):a.normal_release_v2(read(req['platform']['provenance']),req,read)

    def test_mixed_native_attempts_keep_original_evidence_and_require_full_rerun(self):
        req,pub,objects,put,read=self.fixture();original=dict(objects)
        part=json.loads(read(pub['native_parts']['rainbond/arm64']));part['producer']['attempt']=1
        pub['native_parts']['rainbond/arm64']=put(part);req['platform']['provenance']=put(pub)
        with self.assertRaises(c.ProducerAttemptMismatch)as raised:a.normal_release_v2(read(req['platform']['provenance']),req,read)
        self.assertEqual(raised.exception.record()['action'],'rerun_all_producer_jobs')
        self.assertTrue(all(objects[key]==body for key,body in original.items()))


if __name__=='__main__':unittest.main()
