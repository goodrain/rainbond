import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dev_build_proof import canonical, sha
import esgz_proof as proof


# capability_id: rainbond.release.esgz-producer-binding
class EsGZProofTests(unittest.TestCase):
    def fixture(self):
        version='v6.13.0-release'; role='rbd-api'; documents={};configs={}
        native={};source_configs={}
        def graph(compressed):
            rows=[]
            for arch in ('amd64','arm64'):
                config=canonical({'os':'linux','architecture':arch,'rootfs':{'type':'layers','diff_ids':['sha256:'+'9'*64]},
                                  'config':{'Env':['PRIVATE_TEST_VALUE=do-not-archive']}})
                checksum='sha256:'+sha(config)
                value=canonical({'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json',
                    'config':{'digest':checksum,'size':len(config),'mediaType':'application/vnd.oci.image.config.v1+json'},
                    'layers':[{'digest':'sha256:'+('1'if compressed else'2')*64,'size':123,'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip'}]})
                digest='sha256:'+sha(value);documents[digest]=value;configs[digest]=config
                rows.append({'digest':digest,'size':len(value),'platform':{'os':'linux','architecture':arch}})
                if not compressed:native[arch]=digest;source_configs[arch]=checksum
            index=canonical({'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json','manifests':rows})
            checksum='sha256:'+sha(index);documents[checksum]=index
            return checksum
        source_index=graph(False);output_index=graph(True)
        source='docker.io/rainbond/'+role+':'+version+'@'+source_index
        provenance={'images':{role:{'image':source,'children':{arch:'docker.io/rainbond/'+role+':'+version+'@'+native[arch]for arch in native},'configs':source_configs}},
            'registry_refs':[{'role':role,'reference':source,'alias_of':None}]}
        reference={'file_sha256':'f'*64};identity={'repository':'goodrain/rainbond','run_id':5,'attempt':2,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'}
        metadata={'containerimage.digest':output_index};calls=[]
        def registry(argv):
            calls.append(argv);command,ref=argv[1],argv[2]
            if command=='digest':return output_index.encode()
            checksum=ref.split('@')[1]
            if command=='manifest':return documents[checksum]
            if command=='config':return configs[checksum]
            raise AssertionError('unexpected registry request')
        return provenance,reference,identity,role,version,metadata,registry,documents,configs,calls

    def test_actual_source_digests_and_config_are_compared_to_both_public_outputs(self):
        args=self.fixture();receipt=proof.verify_conversion(*args[:7])
        self.assertEqual(receipt['source_image'],args[0]['images']['rbd-api']['image'])
        self.assertEqual(receipt['source_config_digest'],args[0]['images']['rbd-api']['configs'])
        self.assertEqual(receipt['output']['index_digest'],args[5]['containerimage.digest'])
        self.assertTrue(receipt['ready']);self.assertFalse(receipt['test_only'])
        self.assertTrue(any('registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-api@'in call[-1]for call in args[-1]))
        self.assertNotIn('PRIVATE_TEST_VALUE',json.dumps(receipt))
        self.assertTrue(all(receipt['output']['native'][arch]['config_digest']==receipt['source_config_digest'][arch]for arch in proof.ARCHES))

    def test_changed_source_child_config_metadata_or_public_tag_rejects_conversion(self):
        for mutate in ('source-image','source-child','source-config','output-metadata','mirror-tag','malformed-bytes'):
            args=list(self.fixture());provenance=args[0];metadata=args[5];registry=args[6]
            if mutate=='source-image':provenance['images']['rbd-api']['image']='docker.io/evil/rbd-api:latest@sha256:'+'a'*64
            if mutate=='source-child':provenance['images']['rbd-api']['children']['amd64']='docker.io/rainbond/rbd-api:v6.13.0-release@sha256:'+'a'*64
            if mutate=='source-config':provenance['images']['rbd-api']['configs']['amd64']='sha256:'+'a'*64
            if mutate=='output-metadata':metadata['containerimage.digest']='sha256:'+'a'*64
            def corrupt(argv):
                if mutate=='mirror-tag'and argv[1]=='digest'and 'aliyuncs'in argv[-1]:return ('sha256:'+'b'*64).encode()
                if mutate=='malformed-bytes'and argv[1]=='config':return b'{}'
                return registry(argv)
            args[6]=corrupt
            with self.subTest(mutate=mutate),self.assertRaises(ValueError):proof.verify_conversion(*args[:7])

    def test_changed_actual_output_config_cannot_claim_content_preservation(self):
        args=list(self.fixture());objects,configs=args[7:9]
        index=json.loads(objects[args[5]['containerimage.digest']]);child=index['manifests'][0]
        old=json.loads(objects[child['digest']]);raw=canonical({'os':'linux','architecture':'amd64','rootfs':{'diff_ids':[]}})
        old['config']={'digest':'sha256:'+sha(raw),'size':len(raw)}
        changed=canonical(old);child['digest']='sha256:'+sha(changed);child['size']=len(changed)
        objects[child['digest']]=changed;configs[child['digest']]=raw
        changed_index=canonical(index);checksum='sha256:'+sha(changed_index);objects[checksum]=changed_index
        args[5]['containerimage.digest']=checksum
        old_registry=args[6]
        args[6]=lambda argv:checksum.encode()if argv[1]=='digest'else old_registry(argv)
        with self.assertRaisesRegex(ValueError,'config differs'):proof.verify_conversion(*args[:7])

    def test_producer_ref_is_original_current_attempt_and_not_a_synthetic_file(self):
        from upgrade_release_gate_test import UpgradeGateTests
        from release_build_proof import encode
        with tempfile.TemporaryDirectory()as directory:
            _,_,identity,reference,env,store,encoded=UpgradeGateTests().producer_fixture(Path(directory))
            actual=proof.current_producer(encoded,'v6.13.0-release',env,store.reader)
            self.assertEqual(actual[2],identity)
            for key,value in [('GITHUB_RUN_ID','6'),('GITHUB_RUN_ATTEMPT','2'),('GITHUB_SHA','b'*40),('GITHUB_WORKFLOW_SHA','b'*40)]:
                changed=dict(env,**{key:value})
                with self.subTest(key=key),self.assertRaises(ValueError):proof.current_producer(encoded,'v6.13.0-release',changed,store.reader)
            reference['file_ref']=reference['offline_inputs']['platform'].pop('provenance')
            with self.assertRaises(ValueError):proof.current_producer(encode(reference),'v6.13.0-release',env,store.reader)

    # A conflicting real CI identity must never leak into the fake producer.
    @patch.dict(os.environ, {'GITHUB_REPOSITORY':'fixture/host-ci','GITHUB_RUN_ID':'999',
        'GITHUB_RUN_ATTEMPT':'9','GITHUB_SHA':'e'*40,'GITHUB_WORKFLOW_SHA':'f'*40})
    def test_cli_materializes_digest_FROM_and_original_validated_output_receipt(self):
        from upgrade_release_gate_test import UpgradeGateTests
        import os
        import sys
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory)
            original,_,identity,reference,env,store,encoded=UpgradeGateTests().producer_fixture(root/'producer')
            fixture=self.fixture()
            original['images']['rbd-api']=fixture[0]['images']['rbd-api']
            original['registry_refs']=[row for row in original['registry_refs']if row['role']!='rbd-api']+fixture[0]['registry_refs']
            # Rebind bytes through the actual original Store and typed-ref encoding.
            from release_build_proof import encode
            raw=canonical(original)
            file=store.add('actual-conversion-producer',{'release-provenance.json':raw},run=identity['run_id'])['release-provenance.json']
            reference.update(artifact_id=file['artifact_id'],artifact_name=file['name'],file_name=file['file'],file_sha256=file['sha256'],size=file['size'])
            reference['offline_inputs']['platform']['provenance']=file
            work=root/'work'
            environment={**env,'GITHUB_WORKFLOW_SHA':identity['source_sha'],
                'PRODUCER_REF_AP':encode(reference),'VERSION':'v6.13.0-release','IMAGE':'rbd-api'}
            with patch.dict(os.environ,environment,clear=True),patch.object(proof.offline_inputs,'Resolver',return_value=store.reader):
                with patch.object(sys,'argv',['esgz_proof.py','source','--directory',str(work)]):proof.main()
                self.assertEqual((work/'Dockerfile.esgz').read_text(),'FROM '+fixture[0]['images']['rbd-api']['image']+'\n')
                (work/'buildx-metadata.json').write_bytes(canonical(fixture[5]))
                with patch.object(sys,'argv',['esgz_proof.py','verify','--directory',str(work)]),patch.object(proof,'anonymous_registry',side_effect=fixture[6]):proof.main()
            receipt=json.loads((work/'esgz.json').read_bytes())
            self.assertEqual(receipt['producer'],identity)
            self.assertEqual(receipt['producer_file_sha256'],file['sha256'])
            self.assertNotIn('PRIVATE_TEST_VALUE',(work/'esgz.json').read_text())

    def test_public_registry_reader_clears_auth_and_suppresses_transport_diagnostics(self):
        import subprocess
        with patch('subprocess.run',return_value=subprocess.CompletedProcess([],0,b'{}',b''))as call:
            self.assertEqual(proof.anonymous_registry(['crane','manifest','docker.io/rainbond/rbd-api@sha256:'+'a'*64]),b'{}')
            self.assertEqual(call.call_args.kwargs['env']['DOCKER_CONFIG'],proof.ANONYMOUS_CONFIG)
            self.assertNotIn('GH_TOKEN',call.call_args.kwargs['env'])
        with patch('subprocess.run',return_value=subprocess.CompletedProcess([],1,b'',b'private transport diagnostics')):
            with self.assertRaisesRegex(ValueError,'public OCI metadata read failed'):proof.anonymous_registry(['crane','digest','fixture'])


if __name__=='__main__':unittest.main()
