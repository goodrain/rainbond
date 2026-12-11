"""Keep both native Noble source repairs and physical Pack layer locators exact."""
import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import noble_repair as repair


def h(value):return hashlib.sha256(repair.canonical(value)).hexdigest()


class NobleRepairTests(unittest.TestCase):
    def test_recipe_covers_both_actual_architectures_and_preserves_original_dirty_facts(self):
        recipe=repair.load_recipe()
        self.assertEqual(len(recipe['targets']),64);self.assertEqual(len(recipe['roles']),22)
        self.assertEqual(sum(t['vcs_modified']=='true' for t in recipe['targets']),11)
        for arch in ('amd64','arm64'):
            rows=[t for t in recipe['targets'] if t['architecture']==arch]
            self.assertEqual(len(rows),32)
            self.assertTrue(all(len(t['sha256'])==64 and t['source_commit'] for t in rows))
            upx=next(t for t in rows if t['buildpack_id']=='paketo-buildpacks/upx')
            self.assertIn('-'+arch+'_linux.tar.xz',upx['source_rebuild']['runtime_dependency']['uri'])
            self.assertEqual(upx['original_build_settings']['GOARCH'],arch)
            for item in rows:
                if item['vcs_modified']=='true':
                    self.assertEqual(item['original_dirty_assessment']['original_patch'],'unavailable-not-recovered')
        self.assertNotIn('/private/tmp',json.dumps(recipe))

    def test_original_non_ar_modules_and_native_flags_cannot_silently_change(self):
        modules=[{'path':'example.org/preserved','version':'v1.2.3','sum':'h1:publicfixture'}]
        settings={'GOOS':'linux','GOARCH':'arm64','GOARM64':'v8.0','CGO_ENABLED':'0','-ldflags':'"-s -w"'}
        item={'expected_non_ar_modules_sha256':h(modules),'original_build_settings':settings}
        info='binary: go1.27.4\n\tdep\texample.org/preserved\tv1.2.3\th1:publicfixture\n'
        info+=''.join('\tbuild\t'+key+'='+value+'\n' for key,value in settings.items())
        info+='\tbuild\tvcs.modified=true\n\tbuild\tDefaultGODEBUG=expected\n'
        repair.verify_original_contract(item,info,'expected')
        for wrong in (info.replace('v1.2.3','v1.2.4'),info.replace('CGO_ENABLED=0','CGO_ENABLED=1'),info.replace('GOARCH=arm64','GOARCH=amd64')):
            with self.assertRaises(ValueError):repair.verify_original_contract(item,wrong,'expected')
        with self.assertRaises(ValueError):repair.verify_original_contract(item,info,'different')

    def test_x_net_security_closure_allows_exact_sync_bump_and_rejects_unaudited_version(self):
        old_sync=('v0.24.0','h1:iqiDrGoDgyuvAKrhLQthUEzU/R378N78gXbBjxed7oA=')
        new_sync=repair.X_NET_CLOSURE['golang.org/x/sync']
        modules=[{'path':'golang.org/x/sync','version':old_sync[0],'sum':old_sync[1]}]
        settings={'GOOS':'linux','GOARCH':'arm64','GOARM64':'v8.0','CGO_ENABLED':'0','-ldflags':'"-s -w"'}
        item={'expected_non_ar_modules_sha256':h(modules),'original_build_settings':settings}
        info='binary: go1.27.5\n\tdep\tgolang.org/x/sync\t'+new_sync[0]+'\t'+new_sync[1]+'\n'
        info+=''.join('\tbuild\t'+key+'='+value+'\n' for key,value in settings.items())
        info+='\tbuild\tvcs.modified=true\n\tbuild\tDefaultGODEBUG=expected\n'
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'modules-pre-xnet.json').write_text(json.dumps({'Path':'golang.org/x/sync','Version':old_sync[0]})+'\n')
            (root/'pre-xnet.go.sum').write_text('golang.org/x/sync '+old_sync[0]+' '+old_sync[1]+'\n')
            repair.verify_original_contract(item,info,'expected',pre_xnet_modules=root/'modules-pre-xnet.json',pre_xnet_sum=root/'pre-xnet.go.sum')
            with self.assertRaises(ValueError):
                repair.verify_original_contract(item,info.replace(new_sync[0],'v0.26.0'),'expected',pre_xnet_modules=root/'modules-pre-xnet.json',pre_xnet_sum=root/'pre-xnet.go.sum')

    def fixture(self,root,arch):
        layout=root/'oci';(layout/'blobs/sha256').mkdir(parents=True)
        path='cnb/buildpacks/paketo-buildpacks_fixture/1.2.3/bin/run'
        def layer(data):
            out=io.BytesIO()
            with tarfile.open(fileobj=out,mode='w') as archive:
                for name,payload in [(path,data),('unchanged-license',b'public license')]:
                    member=tarfile.TarInfo(name);member.size=len(payload);member.mode=0o755;archive.addfile(member,io.BytesIO(payload))
                member=tarfile.TarInfo(path.rsplit('/',1)[0]+'/build');member.type=tarfile.SYMTYPE;member.linkname='run';archive.addfile(member)
            return out.getvalue()
        old=layer(b'audited old binary');compressed=gzip.compress(old,mtime=0);old_digest='sha256:'+hashlib.sha256(compressed).hexdigest();old_diff='sha256:'+hashlib.sha256(old).hexdigest()
        (layout/'blobs/sha256'/old_digest.split(':')[1]).write_bytes(compressed)
        old_layer={'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip','digest':old_digest,'size':len(compressed)}
        metadata={'api':'0.10','targets':[{'os':'linux','arch':arch}],'layerDiffID':old_diff}
        config={'os':'linux','architecture':arch,'rootfs':{'type':'layers','diff_ids':[old_diff]},'config':{'Env':['UNCHANGED=yes'],'Labels':{repair.LAYERS_LABEL:json.dumps({'paketo-buildpacks/fixture':{'1.2.3':metadata}}),'unrelated':'retained'}}}
        config_digest,config_size=repair._write_blob(layout,config)
        manifest={'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json','config':{'mediaType':'application/vnd.oci.image.config.v1+json','digest':config_digest,'size':config_size},'layers':[old_layer]}
        digest,size=repair._write_blob(layout,manifest);(layout/'index.json').write_bytes(repair.canonical({'schemaVersion':2,'manifests':[{'mediaType':manifest['mediaType'],'digest':digest,'size':size}]}))
        binary=root/'native-run';binary.write_bytes(b'new native source security binary')
        target={'image_path':'/'+path,'sha256':hashlib.sha256(b'audited old binary').hexdigest()}
        replacement=repair.php_repair.replace_layer(layout/'blobs/sha256'/old_digest.split(':')[1],[target],{path:str(binary)},root/'new.tar.gz')
        return layout,config,manifest,old_diff,{**replacement,'path':str(root/'new.tar.gz')}

    def test_each_native_image_replaces_the_real_layer_and_all_pack_locators_without_overlay(self):
        for arch in ('amd64','arm64'):
            with self.subTest(arch=arch),tempfile.TemporaryDirectory() as directory:
                layout,original_config,original_manifest,old,replacement=self.fixture(Path(directory),arch)
                digest=repair.replace_layout_layers(layout,{old:replacement},{'architecture':arch,'complete':True},arch)
                index=json.loads((layout/'index.json').read_text());self.assertEqual(index['manifests'][0]['digest'],digest)
                manifest=json.loads(repair._blob(layout,index['manifests'][0]).read_text());config=json.loads(repair._blob(layout,manifest['config']).read_text())
                self.assertEqual(len(manifest['layers']),len(original_manifest['layers']))
                self.assertEqual(config['architecture'],arch);self.assertEqual(config['config']['Env'],original_config['config']['Env'])
                metadata=json.loads(config['config']['Labels'][repair.LAYERS_LABEL])['paketo-buildpacks/fixture']['1.2.3']
                self.assertEqual(metadata['layerDiffID'],replacement['diff_id']);self.assertEqual(metadata['api'],'0.10')
                self.assertEqual(config['rootfs']['diff_ids'],[replacement['diff_id']]);self.assertEqual(config['config']['Labels']['unrelated'],'retained')
                with self.assertRaises(ValueError):repair.replace_layout_layers(layout,{}, {},'arm64' if arch=='amd64' else 'amd64')

    def test_native_architecture_mismatch_is_rejected(self):
        with patch.object(repair.platform,'system',return_value='Linux'),patch.object(repair.platform,'machine',return_value='aarch64'):
            repair.native('arm64')
            with self.assertRaises(ValueError):repair.native('amd64')
        with patch.object(repair.platform,'system',return_value='Darwin'),self.assertRaises(ValueError):repair.native('arm64')


class NativeTestFixturePatchTests(unittest.TestCase):
    def test_only_exact_test_patch_bytes_are_allowed_and_other_source_or_test_changes_fail(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);file=root/'dotnet_publish_process_test.go';before=b'original exact test fixture\n';after=b'patched exact test fixture\n';file.write_bytes(before)
            patch={'path':file.name,'before_sha256':hashlib.sha256(before).hexdigest(),'after_sha256':hashlib.sha256(after).hexdigest(),'diff':'explicit reviewed diff\n','diff_sha256':hashlib.sha256(b'explicit reviewed diff\n').hexdigest()}
            self.assertEqual(repair.validate_test_patch_inputs(root,[patch]),[file.name])
            file.write_bytes(after);repair.verify_source_changes({'go.mod','go.sum',file.name},'',root,[patch])
            for other in ('production.go','unrelated_test.go'):
                with self.assertRaises(ValueError):repair.verify_source_changes({'go.mod',other},'',root,[patch])
            file.write_bytes(after+b'additional change')
            with self.assertRaises(ValueError):repair.verify_source_changes({file.name},'',root,[patch])
            with self.assertRaises(ValueError):repair.validate_test_patch_inputs(root,[patch])
            file.write_bytes(before)
            with self.assertRaises(ValueError):repair.validate_test_patch_inputs(root,[{**patch,'diff_sha256':'0'*64}])

    def test_recipe_patch_changes_only_host_default_expectations_not_user_runtime_override(self):
        recipe=repair.load_recipe();patch=recipe['test_patches'][0]
        self.assertEqual(patch['source_commit'],'4748999070089585c303011d7dc645cb499cc6c8')
        self.assertEqual(patch['path'],'dotnet_publish_process_test.go')
        self.assertEqual(hashlib.sha256(patch['diff'].encode()).hexdigest(),patch['diff_sha256'])
        self.assertEqual(patch['diff'].count('"--runtime", "linux-x64"'),3)
        self.assertIn('runtime.GOARCH',patch['diff'])
        self.assertNotIn('"--runtime", "user-value"',patch['diff'])


if __name__=='__main__':unittest.main()
