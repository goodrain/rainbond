"""A second online/lock pair cannot inherit the first run's native/security gate."""
import copy,hashlib,tempfile,unittest
from pathlib import Path
import offline_asset_prepare as assets
import offline_pipeline_test as fixture


class PerRunSourceTests(unittest.TestCase):
    def test_new_source_rejects_stale_gate_before_any_asset_build_and_accepts_fresh_ref(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();request,reader,env,objects,put=fixture.PipelineTests().fixture(root)
            stable={'roi_source':{'repository':'example/fixed-roi','commit':'a'*40,'existing_assets':None},
                    'compressor_source':{'repository':'example/fixed-compressor','commit':'b'*40},
                    'tosutil_source':{'url':'https://buildpack.rainbond.com/fixed-client','sha256':'c'*64},
                    'image_reuse_evidence':None,'limits':{'platform_archive_limit':1024**2,'bootstrap_limit':1024**2}}
            def source(base):return {'schema_version':1,'kind':'rainbond-offline-source-preparation','mode':request['mode'],**copy.deepcopy(stable),
                'base_inputs':base,'chart':request['roi_assets']['chart'],'cluster_config':request['roi_assets']['cluster_config']}
            base={k:copy.deepcopy(request[k])for k in('intent','online_manifest','lock','online_gates','platform','cnb_parts')}
            first=source(base);raw=assets.roi_authority.canonical(first);assets.validate_source(raw,hashlib.sha256(raw).hexdigest(),reader)
            lock=__import__('json').loads(reader.read(base['lock']));lock['source_generation']=2;new_lock=put(lock)
            online=__import__('json').loads(reader.read(base['online_manifest']));online['lock_sha256']=new_lock['sha256'];online['snapshot']='2'*16;new_online=put(online)
            second_base=copy.deepcopy(base);second_base.update(lock=new_lock,online_manifest=new_online);second_base['intent']['snapshot']=online['snapshot']
            stale=source(second_base);raw=assets.roi_authority.canonical(stale)
            with self.assertRaisesRegex(ValueError,'per-run native/security gate'):assets.validate_source(raw,hashlib.sha256(raw).hexdigest(),reader)
            gates=__import__('json').loads(reader.read(base['online_gates']));gates.update(online_manifest_sha256=new_online['sha256'],lock_sha256=new_lock['sha256'])
            second_base['online_gates']=put(gates);fresh=source(second_base);raw=assets.roi_authority.canonical(fresh)
            assets.validate_source(raw,hashlib.sha256(raw).hexdigest(),reader)
            self.assertEqual(stable, {k:first[k]for k in stable});self.assertEqual(first['base_inputs'],base)


if __name__=='__main__':unittest.main()
