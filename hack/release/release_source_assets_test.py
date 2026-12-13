import base64
import copy
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
import urllib.request
import os
import sys
from unittest.mock import patch
from types import SimpleNamespace

import release_source_assets as assets


def archive(comment=None):
    body=io.BytesIO()
    with tarfile.open(fileobj=body,mode='w:gz',pax_headers={'comment':comment}if comment else {})as tar:
        row=tarfile.TarInfo('source/package.py');row.size=3;tar.addfile(row,io.BytesIO(b'raw'))
    return body.getvalue()


class SourceAssetTests(unittest.TestCase):
    def setUp(self):
        env={k:v for k,v in os.environ.items()if k!='REVIEWED_ROI_SOURCE_SHA'}
        ambient=patch.dict(os.environ,env,clear=True)
        ambient.start();self.addCleanup(ambient.stop)
        dependency=patch.object(assets,'capture_fixed_sources',return_value={'schema_version':1,'kind':'fixture-fixed-sources',
            'roi_source':{'repository':'goodrain/roi','commit':'6'*40}})
        self.fixed_sources=dependency.start();self.addCleanup(dependency.stop)

    def test_cli_capture_pin_actual_artifact_bind_and_restore_original_bytes(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
        import release_entry,release_intent,offline_inputs
        from release_entry_test import MemoryAPI
        from release_intent_test import fixture,prepared,observation,e2e_result
        state,lock,manifest=fixture('production');state=prepared(state,lock,manifest)
        state=release_entry.continuation.advance(state,observation(state));state['e2e']=e2e_result(state)
        state['reviewed_private_sources']={'roi_source_sha':'6'*40}
        memory=MemoryAPI();store=release_entry.Journal(memory,state['repository'],state['id']);store.save(state,{'lock.json':lock,'manifest.json':manifest})
        chart_queries=[]
        def api(method,path,body=None,missing=False):
            if '/git/'in path:return memory(method,path,body,missing)
            if '/rainbond-chart/commits/'in path:chart_queries.append(path);return {'sha':'5'*40}
            return {'name':'release-source-assets-100-1','expired':False,'digest':'sha256:'+'b'*64,'workflow_run':{'id':100,'head_sha':'a'*40}}
        docker=b'RUN git clone --depth=1 -b main https://github.com/goodrain/rainbond-chart /app/ui/rainbond-chart\n'
        def read(repo,path,ref):return docker if path=='Dockerfile'else('GITEE_URL='+assets.GITEE+'\n').encode()
        def fetch(url,path):Path(path).write_bytes(archive('5'*40 if'codeload'in url else None))
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);captured=root/'capture'
            env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'100','GITHUB_RUN_ATTEMPT':'1','GITHUB_SHA':'a'*40,
                'CONTINUATION_ID':state['id'],'GH_TOKEN':'placeholder','GITHUB_OUTPUT':str(root/'output'),
                'SOURCE_ARTIFACT_ID':'42','SOURCE_ARTIFACT_DIGEST':'b'*64,'SOURCE_ARTIFACT_NAME':'release-source-assets-100-1'}
            def run(argv,**kwargs):
                destination=Path(argv[argv.index('--dir')+1])
                for p in captured.iterdir():
                    if p.is_file():(destination/p.name).write_bytes(p.read_bytes())
                return SimpleNamespace(returncode=0)
            def cli(command,target):
                with patch.dict(os.environ,env,clear=True),patch('sys.argv',['release_source_assets.py',command,'--version',state['version'],'--output',str(target)]),\
                     patch.object(release_entry,'API',return_value=api),patch.object(assets,'read_source',read),patch.object(assets,'download',fetch),\
                     patch.object(offline_inputs.Resolver,'api',side_effect=lambda path:api('GET',path.lstrip('/'))),\
                     patch.object(assets.subprocess,'run',run):assets.main()
            cli('prepare',captured)
            self.assertIn('release_source_assets_pending',store.load()['state'])
            self.assertNotIn('release_source_assets',store.load()['state'])
            cli('bind',captured)
            reference=store.load()['state']['release_source_assets']
            self.assertEqual(reference['artifact_id'],42)
            cli('prepare',root/'retry')
            self.assertEqual((root/'retry/source-assets.json').read_bytes(),(captured/'source-assets.json').read_bytes())
            self.assertEqual(len(chart_queries),1)
            self.assertIn('reused=true',(root/'output').read_text())
            self.assertTrue(all(call[2]['force']is False for call in memory.calls if call[0]=='PATCH'))
            previous=store.load();changed=previous['state']
            changed['release_source_assets']['offline_sources']['roi_source']['commit']='f'*40
            store.save(changed,previous['files'],expected=previous['revision'])
            with self.assertRaises(ValueError):cli('prepare',root/'invalid-cached-roi')
            self.assertFalse((root/'invalid-cached-roi').exists())

    def download_fixture(self, url, path, body):
        seen=[]
        def open_request(request, timeout):
            seen.append((request,timeout));return io.BytesIO(body)
        opener=SimpleNamespace(open=open_request)
        with patch.object(assets.urllib.request,'build_opener',return_value=opener) as factory:
            assets.download(url,path)
        self.assertEqual(factory.call_args.args,(assets.SourceRedirect,))
        return seen

    def test_gitee_download_uses_the_same_user_agent_proven_by_anonymous_installer_comparison(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'sdk.tar.gz';body=archive();seen=self.download_fixture(assets.GITEE,path,body)
            request,timeout=seen[0]
            self.assertIsInstance(request,urllib.request.Request)
            self.assertEqual(request.full_url,assets.GITEE)
            self.assertEqual(dict(request.header_items()),{'User-agent':'curl/8.7.1'})
            self.assertEqual(timeout,120)
            self.assertEqual(path.read_bytes(),body)
            self.assertEqual(assets.archive_identity(path)['sha256'],assets.sha(body))

    def test_chart_download_retains_its_existing_request_and_has_no_gitee_compatibility_header(self):
        with tempfile.TemporaryDirectory() as folder:
            url='https://codeload.github.com/goodrain/rainbond-chart/tar.gz/'+'a'*40
            seen=self.download_fixture(url,Path(folder)/'chart.tar.gz',archive())
            self.assertEqual(seen,[(url,120)])

    def test_verified_agent_is_preserved_only_across_the_original_approved_https_redirects(self):
        request=urllib.request.Request(assets.GITEE,headers={'User-Agent':'curl/8.7.1'})
        redirect=assets.SourceRedirect()
        safe='https://archive.gitee.com/repository/archive/source.tar.gz'
        actual=redirect.redirect_request(request,None,302,'',{},safe)
        self.assertEqual(actual.get_header('User-agent'),'curl/8.7.1')
        for url in ['http://gitee.com/archive.tgz','https://gitee.com.evil.invalid/archive.tgz',
                    'https://other.invalid/archive.tgz','https://user@gitee.com/archive.tgz',
                    'https://user:fixture@gitee.com/archive.tgz']:
            with self.subTest(url=url),self.assertRaises(ValueError):redirect.redirect_request(request,None,302,'',{},url)

    def test_http_200_html_remains_rejected_before_capture_descriptor_is_written(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);state={'id':'1'*64,'sources':{'console':'2'*40},'e2e':{},
                'candidate':{'manifest_sha256':'3'*64},'lock':{'sha256':'4'*64},
                'reviewed_private_sources':{'roi_source_sha':'6'*40}}
            def read(repo,path,ref):
                return b'RUN git clone --depth=1 -b main https://github.com/goodrain/rainbond-chart' if path=='Dockerfile' else ('GITEE_URL='+assets.GITEE+'\n').encode()
            def open_request(request,timeout):
                url=request.full_url if isinstance(request,urllib.request.Request) else request
                return io.BytesIO(b'<!doctype html><html>download page</html>' if url==assets.GITEE else archive('5'*40))
            with patch.object(assets.urllib.request,'build_opener',return_value=SimpleNamespace(open=open_request)):
                with self.assertRaises(tarfile.ReadError):assets.capture(state,root,read,lambda path:{'sha':'5'*40})
            self.assertFalse((root/'source-assets.json').exists())

    def test_http_compatibility_keeps_size_and_interruption_cleanup_bounds(self):
        for kind in ('size','interrupted'):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory() as folder:
                path=Path(folder)/'sdk.tar.gz'
                class Interrupted(io.BytesIO):
                    def read(self,*args):raise OSError('fixture interrupted')
                response=io.BytesIO(b'123456') if kind=='size' else Interrupted()
                with patch.object(assets,'MAX_ARCHIVE',5),patch.object(assets.urllib.request,'build_opener',return_value=SimpleNamespace(open=lambda *a,**k:response)):
                    with self.assertRaises((ValueError,OSError)):assets.download(assets.GITEE,path)
                self.assertFalse(path.exists())

    def test_unsafe_archive_links_and_provider_redirect_are_rejected(self):
        with tempfile.TemporaryDirectory()as directory:
            path=Path(directory)/'bad.tar.gz'
            with tarfile.open(path,'w:gz')as tar:
                link=tarfile.TarInfo('source/link');link.type=tarfile.SYMTYPE;link.linkname='/outside';tar.addfile(link)
            with self.assertRaises(ValueError):assets.archive_identity(path)
        with self.assertRaises(ValueError):assets.SourceRedirect().redirect_request(None,None,302,'',{},'http://outside.invalid/path')
    def capture_fixture(self,directory):
        state={'id':'1'*64,'sources':{'console':'2'*40},'e2e':{'result':'fixture'},
            'candidate':{'manifest_sha256':'3'*64},'lock':{'sha256':'4'*64},
            'reviewed_private_sources':{'roi_source_sha':'6'*40}}
        docker=b'RUN git clone --depth=1 -b main https://github.com/goodrain/rainbond-chart /app/ui/rainbond-chart\n'
        installer=('GITEE_URL='+assets.GITEE+'\n').encode();calls=[]
        def read(repo,path,ref):return docker if path=='Dockerfile'else installer
        def fetch(url,path):calls.append(url);Path(path).write_bytes(archive('5'*40 if 'codeload.github.com'in url else None))
        row=assets.capture(state,directory,read,lambda path:{'sha':'5'*40},fetch)
        return state,row,calls,fetch

    # capability_id: rainbond.release.reviewed-private-source-pins
    def test_capture_uses_the_journal_reviewed_roi_commit_without_reselecting_main(self):
        from offline_source_rules import capture
        self.fixed_sources.side_effect=capture
        roi='6'*40;api_calls=[]
        version=b'DefaultRKE2Version = "v1.32.7+rke2r1"\n'
        def api(path):
            api_calls.append(path)
            if path=='repos/goodrain/rainbond-chart/commits/main':return {'sha':'5'*40}
            if path=='repos/goodrain/roi/commits/'+roi:return {'sha':roi}
            if path=='repos/facebook/zstd/commits/v1.5.7':return {'sha':'7'*40}
            if path=='repos/goodrain/roi/contents/pkg/version/version.go?ref='+roi:
                return {'type':'file','encoding':'base64','size':len(version),'content':base64.b64encode(version).decode()}
            self.fail('unexpected source resolution: '+path)
        state={'id':'1'*64,'sources':{'console':'2'*40},'e2e':{},
            'candidate':{'manifest_sha256':'3'*64},'lock':{'sha256':'4'*64},
            'reviewed_private_sources':{'roi_source_sha':roi}}
        def read(repo,path,ref):
            return b'RUN git clone --depth=1 -b main https://github.com/goodrain/rainbond-chart'if path=='Dockerfile'else('GITEE_URL='+assets.GITEE+'\n').encode()
        def fetch(url,path):Path(path).write_bytes(archive('5'*40 if'codeload'in url else None))
        env={'ROI_REPO':'goodrain/roi','TOSUTIL_URL':'https://fixture.volces.com/linux/tosutil','TOSUTIL_SHA256':'a'*64}
        for ambient in ({},{'REVIEWED_ROI_SOURCE_SHA':roi}):
            with self.subTest(ambient=bool(ambient)),tempfile.TemporaryDirectory()as directory,patch.dict(os.environ,{**env,**ambient},clear=True):
                original=dict(os.environ);value=assets.capture(state,Path(directory)/'capture',read,api,fetch)
                self.assertEqual(value['offline_sources']['roi_source']['commit'],roi)
                self.assertEqual(dict(os.environ),original)
        self.assertNotIn('repos/goodrain/roi/commits/main',api_calls)

    def test_missing_invalid_or_conflicting_reviewed_roi_fails_before_source_reads(self):
        state={'id':'1'*64,'sources':{'console':'2'*40},'e2e':{},
            'candidate':{'manifest_sha256':'3'*64},'lock':{'sha256':'4'*64},
            'reviewed_private_sources':{'roi_source_sha':'6'*40}}
        for pin,ambient in ((None,{}),('bad',{}),('6'*40,{'REVIEWED_ROI_SOURCE_SHA':'7'*40})):
            with self.subTest(pin=pin),tempfile.TemporaryDirectory()as directory,patch.dict(os.environ,ambient,clear=True):
                changed=copy.deepcopy(state)
                if pin is None:changed.pop('reviewed_private_sources')
                else:changed['reviewed_private_sources']['roi_source_sha']=pin
                with patch.object(assets,'read_source')as read,patch.object(assets,'download')as fetch:
                    with self.assertRaises(ValueError):assets.capture(changed,Path(directory)/'capture',api=lambda _:self.fail('unreviewed API read'))
                    read.assert_not_called();fetch.assert_not_called();self.fixed_sources.assert_not_called()
                self.assertFalse((Path(directory)/'capture').exists())

    def test_capture_preserves_actual_gitee_and_chart_once_and_retry_never_reselects(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);state,row,calls,fetch=self.capture_fixture(root/'original')
            self.assertEqual(len(calls),2)
            self.assertEqual(row['materials']['openapi-client.tar.gz']['provider'],'gitee')
            self.assertIsNone(row['materials']['openapi-client.tar.gz']['origin_commit'])
            self.assertEqual(row['materials']['chart.tar.gz']['origin_commit'],'5'*40)
            pending={'descriptor':row,'descriptor_sha256':assets.sha(assets.canonical(row))}
            assets.replay_capture(pending,root/'retry',fetch)
            self.assertEqual((root/'retry/source-assets.json').read_bytes(),(root/'original/source-assets.json').read_bytes())
            def changed(url,path):Path(path).write_bytes(archive('6'*40))
            with self.assertRaises(ValueError):assets.replay_capture(pending,root/'changed',changed)

    def test_restore_requires_exact_artifact_scope_and_all_preserved_bytes(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);_,row,_,_=self.capture_fixture(root/'captured')
            reference={'schema_version':1,'repository':'goodrain/rainbond','run_id':'100','artifact_id':42,
                'artifact_name':'release-source-assets-100-1','workflow_source':'a'*40,'artifact_digest':'b'*64,
                'descriptor_sha256':assets.sha((root/'captured/source-assets.json').read_bytes())}
            metadata={'name':reference['artifact_name'],'expired':False,'workflow_run':{'id':100,'head_sha':'a'*40},'digest':'sha256:'+'b'*64}
            def run(argv,**kwargs):
                destination=Path(argv[argv.index('--dir')+1])
                for file in (root/'captured').iterdir():(destination/file.name).write_bytes(file.read_bytes())
                return SimpleNamespace(returncode=0)
            actual=assets.restore(reference,root/'restored',lambda *a:metadata,run)
            self.assertEqual(actual,row)
            metadata['workflow_run']['head_sha']='f'*40
            with self.assertRaises(ValueError):assets.restore(reference,root/'invalid',lambda *a:metadata,run)
    def test_gitee_provider_is_derived_from_original_installer_not_github_owner(self):
        script=b'GITEE_URL=https://gitee.com/zhangsetsail/appstore-sdk-python/repository/archive/python3.tar.gz\n'
        self.assertEqual(assets.installer_url(script),'https://gitee.com/zhangsetsail/appstore-sdk-python/repository/archive/python3.tar.gz')
        with self.assertRaises(ValueError):assets.installer_url(b'GITEE_URL=https://elsewhere.invalid/repo.tar.gz\n')

    def test_actual_archive_sha_bytes_and_optional_commit_are_recorded(self):
        with tempfile.TemporaryDirectory()as directory:
            path=Path(directory)/'sdk.tar.gz';path.write_bytes(archive('1'*40))
            row=assets.archive_identity(path)
            self.assertEqual(row['sha256'],assets.sha(path.read_bytes()))
            self.assertEqual(row['bytes'],path.stat().st_size)
            self.assertEqual(row['origin_commit'],'1'*40)
            path.write_bytes(archive());self.assertIsNone(assets.archive_identity(path)['origin_commit'])

    def test_two_native_consumers_copy_the_same_preserved_bytes_without_redownload(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);source=root/'assets';source.mkdir();body=archive()
            for name in ('chart.tar.gz','openapi-client.tar.gz'):(source/name).write_bytes(body)
            descriptor={'schema_version':1,'materials':{name:{'file':name,'sha256':assets.sha(body),'bytes':len(body)}for name in ('chart.tar.gz','openapi-client.tar.gz')}}
            assets.write(source/'source-assets.json',descriptor)
            for arch in ('amd64','arm64'):
                context=root/arch;context.mkdir()
                assets.materialize(source,descriptor,context)
                self.assertEqual((context/'.release-inputs/openapi-client.tar.gz').read_bytes(),body)
            (source/'openapi-client.tar.gz').write_bytes(body+b'changed')
            with self.assertRaises(ValueError):assets.materialize(source,descriptor,root/'amd64')


if __name__=='__main__':unittest.main()
