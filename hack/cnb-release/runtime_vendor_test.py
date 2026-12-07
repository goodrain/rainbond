"""Normal source preparation and physical package assets, without native kits."""
import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import tomllib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import runtime_vendor as vendor
import release
import noble_repair
import noble_selection

HERE=Path(__file__).resolve().parent

class RuntimeVendorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        with tarfile.open(HERE/'runtime-vendor-fixtures.tar.gz') as tf:
            for m in tf:
                p=self.root/m.name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(tf.extractfile(m).read())
        self.addCleanup(self.tmp.cleanup)
        self.contract=vendor.load_contract()

    def pnpm(self):
        p=json.loads((HERE/'runtime-vendor/pnpm-port2/runtime-profile.json').read_text())
        return {'version':p['version'],'uri':'https://registry.npmjs.org/pnpm/-/pnpm-'+p['version']+'.tgz','checksum':'sha512:'+p['original_checksums']['sha512']}

    def targets(self,v='8.13.0'):
        recipe=noble_repair.load_recipe()
        return [t for t in recipe['targets'] if t['buildpack_id']=='paketo-buildpacks/node-engine' and t['buildpack_version']==v and t['architecture']=='amd64']

    def test_normal_pnpm_preparation_applies_actual_hook_then_keeps_official_dist_identity(self):
        source=self.root/'pnpm';original=self.pnpm();lock={'repository':'goodrain/pnpm-install','commit':self.contract['pnpm']['source_commit']}
        release.prepare_pnpm_source(source,lock,original)
        after=tomllib.loads((source/'buildpack.toml').read_text())
        dep=next(d for d in after['metadata']['dependencies'] if d['id']=='pnpm')
        self.assertEqual((dep['version'],dep['uri'],dep['checksum']),(original['version'],original['uri'],original['checksum']))
        self.assertIn('Runtime.Prepare',(source/'build.go').read_text())
        for name in ['payload.tgz','runtime-profile.json']:
            self.assertEqual((source/'pnpm-security'/name).read_bytes(),(HERE/'runtime-vendor/pnpm-port2'/name).read_bytes())
            self.assertIn('pnpm-security/'+name,after['metadata']['include-files'])
        self.assertEqual(original,self.pnpm())
        with self.assertRaises(ValueError):release.prepare_pnpm_source(source,lock,original)

    def test_unreviewed_pnpm_version_source_checksum_and_changed_source_block_before_mutation(self):
        good={'repository':'goodrain/pnpm-install','commit':self.contract['pnpm']['source_commit']}
        for mode in ['version','checksum','repository','commit','source']:
            with self.subTest(mode=mode):
                source=self.root/('pnpm-'+mode);shutil.copytree(self.root/'pnpm',source);pnpm=self.pnpm();lock=copy.deepcopy(good)
                if mode=='version':pnpm['version']='11.0.0'
                elif mode=='checksum':pnpm['checksum']='sha512:'+'1'*128
                elif mode in ('repository','commit'):lock[mode]='unreviewed'
                else:(source/'build.go').write_text('changed source')
                before=(source/'buildpack.toml').read_bytes()
                with self.assertRaises(ValueError):release.prepare_pnpm_source(source,lock,pnpm)
                self.assertEqual((source/'buildpack.toml').read_bytes(),before)
                self.assertFalse((source/'pnpm-security').exists())

    def test_all_three_real_node_sources_stage_exact_hook_and_assets_in_two_fresh_rounds(self):
        for v in self.contract['node']:
            for round in (1,2):
                source=self.root/(v+'-'+str(round));shutil.copytree(self.root/('node-'+v),source)
                original=tomllib.loads((source/'buildpack.toml').read_text());out=self.root/('out-'+v+'-'+str(round));out.mkdir()
                item=vendor.stage_node(self.targets(v),source,out)
                vendor.verify_node_source(item,source)
                after=tomllib.loads((source/'buildpack.toml').read_text())
                for dep in after['metadata']['dependencies']:
                    self.assertIn(dep,original['metadata']['dependencies'])
                self.assertEqual(after['metadata']['default-versions'],original['metadata']['default-versions'])
                self.assertIn('npmRuntime.Repair',(source/'build.go').read_text())
                self.assertEqual((out/'runtime-buildpack.toml').read_bytes(),(source/'buildpack.toml').read_bytes())
                self.assertIn('npm-security/payload.tgz',after['metadata']['include-files'])
                with self.assertRaises(ValueError):vendor.stage_node(self.targets(v),source,out)

    def test_node_unknown_source_and_runtime_asset_tampering_are_rejected(self):
        for field in ['source_commit','buildpack_version','buildpack_id','source_url']:
            targets=self.targets();targets[0][field]='unreviewed'
            with self.subTest(field=field),self.assertRaises(ValueError):vendor.node_contract(targets)
        source=self.root/'node-8.13.0';(source/'build.go').write_text('tampered')
        with self.assertRaises(ValueError):vendor.stage_node(self.targets(),source,self.root)
        assets=self.root/'assets';shutil.copytree(HERE/'runtime-vendor',assets)
        for name in ['node-port3/payload.tgz','pnpm-port2/runtime-profile.json','node-port3/node-engine-8.13.0.patch.gz']:
            path=assets/name;old=path.read_bytes();path.write_bytes(old+b'bad')
            with self.subTest(name=name),self.assertRaises(ValueError):vendor.load_contract(assets)
            path.write_bytes(old)
        link=assets/'pnpm-port2/payload.tgz';link.unlink();link.symlink_to(HERE/'runtime-vendor/pnpm-port2/payload.tgz')
        with self.assertRaises(ValueError):vendor.load_contract(assets)

    def test_normal_selection_cannot_silently_bypass_hook_for_new_node_composites(self):
        packs={k:{'image':v} for k,v in self.contract['node_roles'].items()}
        sources={'pnpm-install':{'repository':self.contract['pnpm']['repository'],'commit':self.contract['pnpm']['source_commit']}}
        vendor.validate_selection(packs,self.pnpm(),sources)
        for k in packs:
            changed=copy.deepcopy(packs);changed[k]['image']='docker.io/new:'+k+'@sha256:'+'a'*64
            with self.subTest(role=k),self.assertRaisesRegex(ValueError,'reviewed'):vendor.validate_selection(changed,self.pnpm(),sources)
        with self.assertRaises(ValueError):vendor.validate_selection(packs,{**self.pnpm(),'version':'10.35.0'},sources)
        with self.assertRaisesRegex(ValueError,'reviewed'):vendor.validate_selection(packs,self.pnpm(),{'pnpm-install':{'repository':'goodrain/pnpm-install','commit':'a'*40}})

    def test_all_assets_are_in_preparer_lock_and_changed_bytes_invalidate_existing_lock(self):
        hashes=release.preparer_hashes()
        self.assertTrue(vendor.SOURCE_FILES)
        self.assertTrue(set(vendor.SOURCE_FILES)<=set(hashes))
        release.verify_preparers(hashes)
        changed=copy.deepcopy(hashes);changed['runtime-vendor/node-port3/payload.tgz']='1'*64
        with self.assertRaises(ValueError):release.verify_preparers(changed)

    def test_real_node_layer_contains_assets_and_exact_metadata_with_original_sdk_records(self):
        v='8.13.0';source=self.root/('node-'+v);original_meta=(source/'buildpack.toml').read_bytes();out=self.root/'out';out.mkdir()
        vendor.stage_node(self.targets(v),source,out)
        target=copy.deepcopy(self.targets(v)[0]);prefix=target['image_path'].lstrip('/').rsplit('/bin/',1)[0]
        old=b'original binary';target['sha256']=hashlib.sha256(old).hexdigest();raw=io.BytesIO()
        def fixture(extra=None):
            raw=io.BytesIO()
            with tarfile.open(fileobj=raw,mode='w') as tf:
                for name,body in [('/'+target['image_path'].lstrip('/'),old),('/'+prefix+'/buildpack.toml',original_meta),('unrelated-license',b'kept')]+(extra or []):
                    m=tarfile.TarInfo(name);m.size=len(body);m.mode=0o755 if name.endswith('/run') else 0o644;tf.addfile(m,io.BytesIO(body))
                m=tarfile.TarInfo('/'+prefix+'/bin/build');m.type=tarfile.SYMTYPE;m.linkname='run';tf.addfile(m)
            p=self.root/'old.tgz';p.write_bytes(gzip.compress(raw.getvalue(),mtime=0));return p
        binary=self.root/'run';binary.write_bytes(b'rebuilt binary')
        replacements={target['image_path'].lstrip('/'):str(binary),**vendor.node_package_files([target],out)}
        dest=self.root/'new.tgz';result=vendor.replace_layer(fixture(),[target],replacements,dest)
        with tarfile.open(dest) as tf:
            self.assertEqual(tf.extractfile('/'+prefix+'/npm-security/payload.tgz').read(),(source/'npm-security/payload.tgz').read_bytes())
            self.assertEqual(tf.extractfile('/'+prefix+'/buildpack.toml').read(),(source/'buildpack.toml').read_bytes())
            self.assertEqual(tf.extractfile('unrelated-license').read(),b'kept')
            self.assertEqual(tf.getmember('/'+prefix+'/bin/build').linkname,'run')
        self.assertEqual(result['digest'],'sha256:'+hashlib.sha256(dest.read_bytes()).hexdigest())
        for extra in [[(prefix+'/npm-security/payload.tgz',b'injected')],[(prefix+'/npm-security/unreviewed.js',b'injected')],[(prefix,b'not a directory')],[(prefix+'/buildpack.toml',original_meta)]]:
            with self.assertRaises(ValueError):vendor.replace_layer(fixture(extra),[target],replacements,dest)

    def test_generated_assets_keep_pack_absolute_header_contract_for_inherited_and_current_node(self):
        for version in ('8.12.3','8.13.0'):
            with self.subTest(version=version):
                source=self.root/('node-'+version);old_meta=(source/'buildpack.toml').read_bytes()
                output=self.root/('header-output-'+version);output.mkdir()
                vendor.stage_node(self.targets(version),source,output)
                target=copy.deepcopy(self.targets(version)[0]);old=b'original archive fixture'
                target['sha256']=hashlib.sha256(old).hexdigest()
                prefix='/'+target['image_path'].lstrip('/').rsplit('/bin/',1)[0]
                raw=io.BytesIO()
                with tarfile.open(fileobj=raw,mode='w') as archive:
                    for name in (prefix.rsplit('/',1)[0],prefix,prefix+'/bin'):
                        member=tarfile.TarInfo(name);member.type=tarfile.DIRTYPE;member.mode=0o755;archive.addfile(member)
                    for name,body in ((prefix+'/bin/run',old),(prefix+'/buildpack.toml',old_meta)):
                        member=tarfile.TarInfo(name);member.size=len(body);archive.addfile(member,io.BytesIO(body))
                    # The inherited .NET Node layer shares its tar with later modules.
                    other='/cnb/buildpacks/paketo-buildpacks_vsdbg/0.6.52'
                    for name in (other.rsplit('/',1)[0],other):
                        member=tarfile.TarInfo(name);member.type=tarfile.DIRTYPE;archive.addfile(member)
                    member=tarfile.TarInfo(other+'/buildpack.toml');body=b'other module metadata'
                    member.size=len(body);archive.addfile(member,io.BytesIO(body))
                original=self.root/('header-original-'+version+'.tgz');original.write_bytes(gzip.compress(raw.getvalue(),mtime=0))
                with tarfile.open(original) as archive:original_names=archive.getnames()
                binary=self.root/('header-run-'+version);binary.write_bytes(b'replacement archive fixture')
                replacements={target['image_path'].lstrip('/'):str(binary),**vendor.node_package_files([target],output)}
                destination=self.root/('header-result-'+version+'.tgz')
                vendor.replace_layer(original,[target],replacements,destination)
                with tarfile.open(destination) as archive:
                    headers=archive.getmembers();names=[member.name for member in headers]
                    other_index=names.index(other.rsplit('/',1)[0])
                    generated={prefix+'/npm-security/'+name for name in ('payload.tgz','runtime-profile.json')}
                    self.assertEqual([name for name in names if name not in generated],original_names)
                    for name in ('payload.tgz','runtime-profile.json'):
                        member=archive.getmember(prefix+'/npm-security/'+name)
                        self.assertTrue(member.isfile())
                        self.assertLess(names.index(member.name),other_index)
                        expected=(source/'npm-security'/name).read_bytes()
                        self.assertEqual(member.size,len(expected))
                        self.assertEqual(archive.extractfile(member).read(),expected)

    def test_normal_build_entry_prepares_pnpm_before_tests_build_vet_scan_and_package(self):
        class Packaged(Exception):pass
        contract=self.contract['pnpm'];pnpm=self.pnpm();calls=[]
        lock={'sources':{'pnpm-install':{'repository':contract['repository'],'commit':contract['source_commit']}},
              'pnpm':pnpm,'buildpacks':{},'preparer_sha256':release.preparer_hashes(),
              'worker_sha256':{},'registry':'docker.io/rainbond','release':'v1.2.3-release',
              'go_image':'fixed-compiler','tools':{'govulncheck':{'module':'golang.org/x/vuln/cmd/govulncheck','version':'v1.10.0'}}}
        lock['snapshot']=release.snapshot_id(lock);path=self.root/'lock.json';path.write_text(json.dumps(lock));work=self.root/'normal-build'
        def checkout(item,dest):shutil.copytree(self.root/'pnpm',dest)
        def run(argv,**kwargs):
            calls.append([str(x) for x in argv])
            source=work/'pnpm-install'
            self.assertTrue((source/'pnpm-security/payload.tgz').is_file())
            self.assertIn('Runtime.Prepare',(source/'build.go').read_text())
            return '{}'
        def package(source,*args,**kwargs):
            metadata=tomllib.loads((source/'buildpack.toml').read_text())
            self.assertIn('pnpm-security/payload.tgz',metadata['metadata']['include-files'])
            raise Packaged()
        with patch.object(release.buildkit_proof,'verify_sources'),patch.object(release,'select_php_builder',return_value=(None,None)),patch.object(release,'create_buildkit_image',return_value=('fixed-image',{})),patch.object(release,'create_noble_buildpacks',return_value=({},None)),patch.object(release,'ensure_source',side_effect=checkout),patch.object(release,'run',side_effect=run),patch.object(release,'package_buildpack',side_effect=package):
            with self.assertRaises(Packaged):release.build(SimpleNamespace(lock=path,work_dir=work,build_id='round1'))
        endings=[c[c.index('go'):] for c in calls if 'go' in c]
        self.assertEqual(endings[:3],[['go','test','./...','-run','Unit|Runtime'],['go','build','./...'],['go','vet','./...']])
        self.assertTrue(any('golang.org/x/vuln/cmd/govulncheck@v1.10.0' in c for c in calls))

    def test_normal_native_compile_applies_real_hook_and_requires_runtime_tests_build_vet_scans(self):
        target=self.targets()[0];item=self.contract['node']['8.13.0'];source=self.root/'native-source';output=self.root/'native-out';calls=[]
        changed={k for k,v in item['after'].items() if k in item['before'] and v!=item['before'][k]}
        added=set(item['after'])-set(item['before'])|{'npm-security/payload.tgz','npm-security/runtime-profile.json'}
        def checked(argv,**kwargs):
            argv=[str(x) for x in argv];calls.append(argv)
            if argv[:2]==['git','init']:shutil.copytree(self.root/'node-8.13.0',source)
            if 'rev-parse' in argv:return 'f'*40 if argv[-1]=='HEAD^{tree}' else target['source_commit']
            if '--name-only' in argv:return '\n'.join(sorted(changed))
            if 'ls-files' in argv:return '\n'.join(sorted(added))
            if argv[0]=='docker':
                for n in ['go.mod','go.sum']:(output/n).write_bytes((source/n).read_bytes())
                for n in ['source.patch','modules.json']:(output/n).write_text('injected native process receipt')
                elf=bytearray(20);elf[:6]=b'\x7fELF\x02\x01';elf[18:20]=(62).to_bytes(2,'little');(output/'run').write_bytes(elf)
                modules=noble_repair.source_modules([target],noble_repair.load_recipe())
                info='run: go1.27.4\n\tpath\t'+target['main_package']+'\n\tbuild\tCGO_ENABLED=0\n\tbuild\tGOARCH=amd64\n\tbuild\tvcs.revision='+target['source_commit']+'\n\tbuild\tvcs.modified=true\n'
                info+=''.join('\tdep\t'+m['path']+'\t'+m['version']+'\t'+m['sum']+'\n' for m in modules)
                (output/'run-buildinfo.txt').write_text(info);(output/'run-default-godebug.txt').write_text('native-default')
            return ''
        with patch.object(noble_repair,'checked',side_effect=checked),patch.object(noble_repair,'verify_target_contract'):
            rebuilt,evidence=noble_repair.compile_source([target],noble_repair.load_recipe(),'fixed-compiler',source,output,self.root/'cache',{},'amd64')
        prefix=target['image_path'].lstrip('/').rsplit('/bin/',1)[0]
        self.assertIn(prefix+'/npm-security/payload.tgz',rebuilt)
        self.assertEqual(evidence['runtime_npm_repair']['source_contract'],item)
        script=next(c[-1] for c in calls if c[0]=='docker')
        for command in ['go test -p 2 . ./run/... ./fakes/... -count=1','go build -p 2 ./...','go vet -p 2 ./...','govulncheck@v1.10.0 -json','govulncheck@v1.10.0 ./...']:
            self.assertIn(command,script)
        vendor.verify_node_source(item,source,changed,added)
        with self.assertRaises(ValueError):vendor.verify_node_source(item,source,changed|{'unreviewed.go'},added)
        (source/'npm-security/payload.tgz').write_bytes(b'bad')
        with self.assertRaises(ValueError):vendor.verify_node_source(item,source)

    def test_non_node_layer_uses_original_writer_and_unrelated_source_has_no_hook(self):
        self.assertIsNone(vendor.node_contract([{'source_url':'https://example.org/unrelated','buildpack_id':'unrelated'}]))
        self.assertIsNone(vendor.stage_node([{'buildpack_id':'unrelated'}],self.root,self.root))
        self.assertEqual(vendor.node_package_files([{'buildpack_id':'unrelated'}],self.root),{})
        with patch.object(vendor.php_repair,'replace_layer',return_value={'unchanged':True}) as writer:
            self.assertEqual(vendor.replace_layer('original',[],{},'destination'),{'unchanged':True})
            writer.assert_called_once()

if __name__=='__main__':unittest.main()
