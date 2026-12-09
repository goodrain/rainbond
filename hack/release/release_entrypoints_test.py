import copy
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import warnings
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from dev_build_proof import canonical, sha
import release_entrypoints as entrypoints


# capability_id: rainbond.release.fixed-entrypoint-bundle
class ReleaseEntrypointTests(unittest.TestCase):
    def isolated_release_import(self,case):
        root=Path(__file__).resolve().parents[2]
        code='''import importlib,json,sys
from pathlib import Path
root=Path(sys.argv[1]);case=sys.argv[2]
public=root/'hack/release';cnb=root/'hack/cnb-release';assets=root/'hack/offline-acceptance-assets'
sys.path[:0]=[str(public),str(cnb),str(assets)]if case in('publication-first','cached-public-first')else[str(cnb),str(public),str(assets)]
def audit(event,args):
    if event in('socket.connect','socket.bind','subprocess.Popen','os.system','os.exec','os.posix_spawn'):
        raise RuntimeError('unexpected execution during source import')
sys.addaudithook(audit)
if case=='assets-first':
    import assets
    import release
    assert Path(release.__file__).resolve()==cnb/'release.py'
elif case=='cached-public-first':
    import release
    assert Path(release.__file__).resolve()==public/'release.py'
before=sys.modules.get('release')
import release_entrypoints
assert release_entrypoints.file_names('v6.13.0-release')=={'install.sh','upgrade-versions.json','chart.patch','rainbond-6.13.0.tgz'}
assert Path(release_entrypoints.release.__file__).resolve()==public/'release.py'
assert release_entrypoints.release.__name__!='release'
assert sys.modules.get('release')is before
if case=='assets-first':
    assert hasattr(before,'PREPARER_FILES')and not hasattr(before,'chart_version')
elif before is not None:
    assert hasattr(before,'chart_version')and not hasattr(before,'PREPARER_FILES')
print(json.dumps({'case':case,'public_helper':str(Path(release_entrypoints.release.__file__).relative_to(root)),
                  'cached_release_preserved':sys.modules.get('release')is before}))
'''
        environment={name:os.environ[name]for name in('PATH','LANG','TMPDIR','PYTHONPYCACHEPREFIX')if name in os.environ}
        result=subprocess.run([sys.executable,'-c',code,str(root),case],cwd=root,env=environment,
                              capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        return json.loads(result.stdout)

    def test_assets_first_keeps_cached_cnb_release_and_uses_the_public_helper(self):
        result=self.isolated_release_import('assets-first')
        self.assertTrue(result['cached_release_preserved'])
        self.assertEqual(result['public_helper'],'hack/release/release.py')

    def test_public_helper_is_independent_of_search_path_order_without_global_release_cache(self):
        for case in('cnb-first','publication-first','cached-public-first'):
            with self.subTest(case=case):
                result=self.isolated_release_import(case)
                self.assertTrue(result['cached_release_preserved'])
                self.assertEqual(result['public_helper'],'hack/release/release.py')

    def fixture(self):
        from offline_per_run_test import Store
        identity={'repository':'goodrain/rainbond','run_id':500,'attempt':2,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'}
        sources={name:{'kind':'git','repository':'https://github.com/goodrain/'+name,'commit':str(number)*40}
                 for number,name in enumerate(entrypoints.SOURCES,1)}
        proof={'schema_version':2,'kind':'rainbond-normal-release-platform-producer','test_only':False,'tag':'v6.13.0-release',
               'producer':identity,'source_origins':sources}
        for role in ('rbd-api','rainbond','rbd-chaos','rbd-mq','rbd-worker'):
            primary='docker.io/rainbond/'+role+':v6.13.0-release@sha256:'+'a'*64
            proof.setdefault('images',{})[role]={'image':primary,'source_commit':sources['rainbond-console'if role=='rainbond'else'rainbond']['commit']}
            proof.setdefault('registry_refs',[]).extend([{'role':role,'reference':primary,'alias_of':None},
                {'role':role,'reference':'registry.cn-hangzhou.aliyuncs.com/goodrain/'+role+':v6.13.0-release@sha256:'+'b'*64,'alias_of':primary}])
        reference={'schema_version':1,'repository':'goodrain/rainbond','run_id':'500','run_attempt':2,'workflow_source':'a'*40,
                   'version':'v6.13.0-release','file_sha256':sha(canonical(proof))}
        feed=entrypoints.release.upgrade_entry(proof['tag'],'2026-12-10',proof)
        files={'install.sh':b'installer fixture','upgrade-versions.json':canonical([feed])+b'\n','chart.patch':b'', 'rainbond-6.13.0.tgz':b'chart fixture'}
        manifest=entrypoints.manifest(reference,proof,files,'c'*64,'2026-12-09T12:00:00Z')
        return identity,proof,reference,files,manifest

    def artifact(self,root,files,manifest):
        from offline_per_run_test import Store
        identity,proof,reference,_,_=self.fixture()
        store=Store(root)
        store.run(500,attempt=2)
        store.add('release-entrypoints-500.2',{**files,'entrypoints.json':canonical(manifest)},run=500,attempt=2)
        return store,proof,reference

    def test_fetch_materializes_the_exact_original_bundle_without_generating_again(self):
        _,_,_,files,manifest=self.fixture()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);store,proof,reference=self.artifact(root/'api',files,manifest)
            with patch.object(entrypoints,'stage',side_effect=AssertionError('must never regenerate')):
                actual=entrypoints.fetch_from_verified(reference,proof,store.reader,root/'dist')
            self.assertEqual(actual,manifest)
            self.assertEqual({name:(root/'dist'/name).read_bytes()for name in files},files)
            self.assertEqual((root/'dist'/'entrypoints.json').read_bytes(),canonical(manifest))

    def test_other_candidate_hash_missing_file_or_failed_original_parent_rejects(self):
        _,_,_,files,manifest=self.fixture()
        for mutation in ('producer','source','version','file-hash','missing-file','parent-failed','artifact-duplicated'):
            with tempfile.TemporaryDirectory()as directory:
                root=Path(directory);value=copy.deepcopy(manifest);contents=dict(files)
                if mutation=='producer':value['producer']['attempt']=1
                if mutation=='source':value['source_commits']['rainbond']='d'*40
                if mutation=='version':value['version']='v6.12.0-release'
                if mutation=='file-hash':contents['install.sh']=b'different installer'
                if mutation=='missing-file':contents.pop('chart.patch')
                store,proof,reference=self.artifact(root/'api',contents,value)
                if mutation=='parent-failed':store.runs[500,2]['conclusion']='failure'
                if mutation=='artifact-duplicated':store.add('release-entrypoints-500.2',{**files,'entrypoints.json':canonical(manifest)},run=500,attempt=2)
                with self.subTest(mutation=mutation),self.assertRaises((ValueError,KeyError)):
                    entrypoints.fetch_from_verified(reference,proof,store.reader,root/'dist')
                self.assertFalse((root/'dist'/'install.sh').exists())

    def test_valid_hash_bundle_cannot_publish_mq_or_wrong_targets_in_the_upgrade_feed(self):
        _, proof, reference, files, _ = self.fixture()
        for mutation in ('mq', 'extra-role', 'missing-role', 'changed-digest'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory); contents = dict(files)
                entries = json.loads(contents['upgrade-versions.json'])
                images = entries[0]['images']
                if mutation == 'mq':
                    images['rbd-mq'] = 'registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-mq:v6.13.0-release@sha256:' + 'b'*64
                elif mutation == 'extra-role': images['rbd-hub'] = next(iter(images.values()))
                elif mutation == 'missing-role': images.pop('rbd-worker')
                else: images['rbd-api'] = images['rbd-api'].rsplit('@', 1)[0] + '@sha256:' + 'd'*64
                contents['upgrade-versions.json'] = canonical(entries) + b'\n'
                value = entrypoints.manifest(reference, proof, contents, 'c'*64, '2026-12-10T00:00:00Z')
                store, original, source = self.artifact(root/'api', contents, value)
                with self.assertRaises(ValueError):
                    entrypoints.fetch_from_verified(source, original, store.reader, root/'dist')
                self.assertFalse((root/'dist/install.sh').exists())

    def test_archive_paths_duplicates_symlinks_and_declared_size_are_bounded(self):
        for filename,mode,duplicate in [('../install.sh',0,False),('install.sh',stat.S_IFLNK,False),('install.sh',0,True)]:
            stream=io.BytesIO()
            with zipfile.ZipFile(stream,'w')as archive:
                row=zipfile.ZipInfo(filename);row.external_attr=mode<<16;archive.writestr(row,b'x')
                if duplicate:
                    with warnings.catch_warnings():
                        warnings.simplefilter('ignore',UserWarning);archive.writestr(filename,b'x')
            with self.subTest(filename=filename,duplicate=duplicate),self.assertRaises(ValueError):
                entrypoints.unpack(stream.getvalue())

    def test_fetch_cli_reuses_original_proof_files_and_rejects_changed_local_bytes(self):
        import release_build_proof
        _,_,reference,files,manifest=self.fixture()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);store,proof,reference=self.artifact(root/'api',files,manifest)
            proof_path=root/'release-provenance.json';proof_path.write_bytes(canonical(proof))
            reference_path=root/'producer-reference.json';reference_path.write_bytes(canonical(reference))
            arguments=['release_entrypoints.py','fetch','--producer-ref-ap',release_build_proof.encode(reference),
                '--version',proof['tag'],'--output',str(root/'dist'),'--proof',str(proof_path),'--reference',str(reference_path)]
            with patch.object(sys,'argv',arguments),patch.object(entrypoints.offline_inputs,'Resolver',return_value=store.reader),\
                 patch.object(entrypoints.producer,'fetch_reference',side_effect=AssertionError('must reuse validated proof')):
                entrypoints.main()
            self.assertEqual((root/'dist'/'install.sh').read_bytes(),files['install.sh'])
            proof_path.write_bytes(canonical(dict(proof,test_only=True)))
            with patch.object(sys,'argv',arguments),patch.object(entrypoints.offline_inputs,'Resolver',return_value=store.reader),\
                 self.assertRaises(ValueError):entrypoints.main()
            self.assertEqual((root/'dist'/'install.sh').read_bytes(),files['install.sh'])

    def test_staging_uses_fixed_console_feed_and_chart_sources_and_stamps_before_publication(self):
        import release_build_proof
        _,proof,reference,_,_=self.fixture()
        version=proof['tag'];binding={'chart_origin':proof['source_origins']['rainbond-chart']};reads=[];commands=[]
        def restore(encoded,tag,output,**kwargs):
            self.assertTrue(kwargs['producer_only']);self.assertTrue(kwargs['preparation_only'])
            root=Path(output);root.mkdir(parents=True)
            (root/'release-provenance.json').write_bytes(canonical(proof))
            (root/'offline-source-bindings.json').write_bytes(canonical(binding))
            return proof
        def read(repo,name,commit):
            reads.append((repo,name,commit))
            if name=='script/install-rainbond.sh':return b"#!/bin/sh\nRAINBOND_VERSION=${VERSION:-'v6.12.0-release'}\n"
            if name=='hack/release/upgrade-versions.json':return b'[]\n'
            raise AssertionError('unexpected source')
        def chart(actual,bound,root):
            self.assertEqual(actual,proof);self.assertEqual(bound,binding)
            root=Path(root);root.mkdir()
            (root/'Chart.yaml').write_text('name: rainbond\nversion: 6.12.0\n')
            (root/'values.yaml').write_text('Cluster:\n  installVersion: v6.12.0-release\n')
        def command(argv):
            commands.append(argv)
            if argv[:2]==['helm','package']:
                destination=Path(argv[argv.index('--destination')+1]);(destination/'rainbond-6.13.0.tgz').write_bytes(b'packaged exact chart')
            if argv[0]=='git':return b'diff fixed chart\n'
            return b''
        # Exercise real feed generation when the producer-aware release helper is installed.
        with tempfile.TemporaryDirectory()as directory,patch.object(entrypoints.producer,'fetch_reference',side_effect=restore),\
             patch.object(entrypoints,'read_source',side_effect=read),patch.object(entrypoints,'checkout_chart',side_effect=chart):
            root=Path(directory);output=root/'dist'
            actual=entrypoints.stage(release_build_proof.encode(reference),version,output,published_at='2026-12-09T12:00:00Z',
                                     environment={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'2','GITHUB_SHA':'a'*40},runner=command)
            self.assertEqual(actual['source_commits'],{name:row['commit']for name,row in proof['source_origins'].items()})
            self.assertEqual(actual['feed_base_sha256'],sha(b'[]\n'))
            self.assertIn(version,(output/'install.sh').read_text())
            feed=json.loads((output/'upgrade-versions.json').read_bytes())
            self.assertTrue(all('@sha256:'in image for image in feed[0]['images'].values()))
            self.assertEqual(reads,[('goodrain/rainbond-console','script/install-rainbond.sh',proof['source_origins']['rainbond-console']['commit']),
                                    ('goodrain/rainbond','hack/release/upgrade-versions.json',proof['source_origins']['rainbond']['commit'])])
            self.assertTrue(any(argv[:2]==['helm','lint']for argv in commands))
            self.assertTrue(any(argv[:2]==['helm','package']for argv in commands))


if __name__=='__main__':unittest.main()
