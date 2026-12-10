import base64
import copy
import gzip
import json
from pathlib import Path
import tempfile
import unittest
import os
from types import SimpleNamespace
from unittest.mock import patch

import release_build_proof as proof


def fixture():
    lock = b'{"release":"v6.11.1-release","snapshot":"aaaaaaaaaaaaaaaa"}\n'
    go, console = b'catalog\n', b'defaults\n'
    manifest = proof.canonical({'release':'v6.11.1-release','snapshot': 'a' * 16, 'lock_sha256': proof.sha(lock),
        'generated_files': {'util/constants/cnb_release_generated.go': proof.sha(go)},
        'console_generated_files': {'console/utils/cnb_build.py': proof.sha(console)}})
    context = {'schema_version': 1, 'kind': 'rainbond-release-context', 'intent_id': '9' * 64,
        'binding_sha256': '8' * 64, 'journal_commit':'e'*40, 'origin_run_id': '100', 'mode': 'production', 'version': 'v6.11.1-release', 'release':'v6.11.1-release',
        'online_manifest_sha256': proof.sha(manifest), 'lock_sha256': proof.sha(lock), 'snapshot': 'a' * 16,
        'sources': {name: str(i) * 40 for i, name in enumerate(proof.REPOSITORIES, 1)},
        'source_assets': {'repository':'goodrain/rainbond','artifact_id':42,'run_id':'100','descriptor_sha256':'7'*64}}
    files = {'hack/cnb-release/lock.json': lock, 'hack/cnb-release/cnb-release.json': manifest,
        'util/constants/cnb_release_generated.go': go, 'console/utils/cnb_build.py': console}
    return context, files


class ReleaseBuildProofTests(unittest.TestCase):
    def registry_fixture(self):
        context,_=fixture();chosen={};objects={};configs={};indices={};env={'GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'2','GITHUB_SHA':'a'*40,'GITHUB_REPOSITORY':'goodrain/rainbond'}
        for component in proof.ROLES:
            children=[]
            for arch in proof.ARCHES:
                labels={'org.opencontainers.image.revision':context['sources'][proof.OWNERS[component]]}
                config=proof.canonical({'os':'linux','architecture':arch,'config':{'Labels':labels,'Env':['PRIVATE_SETTING=fixture-only']}})
                descriptor={'digest':'sha256:'+proof.sha(config),'size':len(config)}
                body=proof.canonical({'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json','config':dict(descriptor,mediaType='application/vnd.oci.image.config.v1+json'),'layers':[{'digest':'sha256:'+proof.sha((component+arch).encode()),'size':1,'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip'}]})
                native_digest='sha256:'+proof.sha(body);objects[native_digest]=body;configs[native_digest]=config
                children.append({'digest':native_digest,'size':len(body),'platform':{'os':'linux','architecture':arch}})
                row={'schema_version':1,'component':component,'architecture':arch,'role':proof.ROLES[component],
                    'run_id':'500','run_attempt':1,'repository':'goodrain/rainbond','workflow_source':'a'*40,
                    'context_sha256':proof.sha(proof.canonical(context)),'version':context['version'],
                    'source_commit':context['sources'][proof.OWNERS[component]],'buildx_digest':native_digest,'labels':labels,
                    'original_dockerfile_sha256':proof.sha(b'original fixture Dockerfile'),'actual_dockerfile_sha256':proof.sha(b'actual fixture Dockerfile')}
                chosen[component,arch]={'path':'fixture','sha256':proof.sha(proof.canonical(row)),'record':row}
            index=proof.canonical({'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json','manifests':children});checksum='sha256:'+proof.sha(index);objects[checksum]=index;indices[proof.ROLES[component]]=checksum
        nested={'materials':{'chart.tar.gz':{'provider':'github','origin_commit':'6'*40,'source_uri':'https://codeload.github.com/goodrain/rainbond-chart/tar.gz/'+'6'*40,'sha256':'7'*64,'bytes':100},
            'openapi-client.tar.gz':{'provider':'gitee','origin_commit':None,'source_uri':'https://gitee.com/zhangsetsail/appstore-sdk-python/repository/archive/python3.tar.gz','sha256':'8'*64,'bytes':100}}}
        for arch in proof.ARCHES:
            row=chosen['console',arch]['record'];row['nested_inputs']=nested;row['ui_buildx_digest']=chosen['ui',arch]['record']['buildx_digest']
        for row in chosen.values():row['sha256']=proof.sha(proof.canonical(row['record']))
        def registry(argv):
            ref=argv[-1]
            if argv[1]=='digest':return indices[ref.split('/')[-1].split(':')[0]].encode()
            checksum=ref.split('@')[1]
            if checksum not in objects and checksum not in configs:raise ValueError('missing original registry object')
            return configs[checksum] if argv[1]=='config' else objects[checksum]
        jobs=[{'id':number,'name':'build / native-'+c+'-'+a,'head_sha':'a'*40,'status':'completed','conclusion':'success'}
              for number,(c,a)in enumerate(chosen,1)]
        return context,chosen,registry,objects,configs,jobs,env

    def test_all15_registry_refs_link_exact_native_outputs_and_no_config_env_is_saved(self):
        context,chosen,registry,objects,configs,jobs,env=self.registry_fixture()
        refs=proof.registry_receipt(context,chosen,registry)
        self.assertEqual(len(refs),15)
        self.assertEqual({r['role']for r in refs},set(proof.ROLES.values()))
        self.assertNotIn('PRIVATE_SETTING',json.dumps(refs))
        changed=copy.deepcopy(chosen);changed['api','amd64']['record']['buildx_digest']='sha256:'+'f'*64
        with self.assertRaises(ValueError):proof.registry_receipt(context,changed,registry)
        def wrong_config(argv):
            return b'{}' if argv[1]=='config' else registry(argv)
        with self.assertRaises(ValueError):proof.registry_receipt(context,chosen,wrong_config)
        with patch.dict(os.environ,env,clear=True):
            native=proof.native_jobs(context,chosen,lambda path:{'jobs':jobs})
        self.assertEqual(len(native),16)
        jobs[0]['conclusion']='failure'
        with patch.dict(os.environ,env,clear=True):
            with self.assertRaises(ValueError):proof.native_jobs(context,chosen,lambda path:{'jobs':jobs})

    def test_original_parts_support_partial_retry_without_context_or_source_rebinding(self):
        context,chosen,_,_,_,_,env=self.registry_fixture()
        with tempfile.TemporaryDirectory()as directory:
            paths=[]
            for i,row in enumerate(chosen.values()):
                path=Path(directory)/str(i);proof.write(path,row['record']);paths.append(path)
            with patch.dict(os.environ,env,clear=True):
                values=proof.parts(paths,context)
                self.assertEqual(len(values),16)
                self.assertTrue(all(r['record']['run_attempt']==1 for r in values.values()))
                bad=copy.deepcopy(chosen['api','amd64']['record']);bad['run_id']='999';proof.write(paths[0],bad)
                with self.assertRaises(ValueError):proof.parts(paths,context)

    def test_original_buildx_root_index_is_retained_without_flattening_into_child(self):
        context,chosen,registry,objects,configs,jobs,env=self.registry_fixture()
        row=chosen['api','amd64']['record'];child=row['buildx_digest']
        wrapper=proof.canonical({'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json',
            'manifests':[{'digest':child,'size':len(objects[child]),'platform':{'os':'linux','architecture':'amd64'}}]})
        root='sha256:'+proof.sha(wrapper);objects[root]=wrapper;row['buildx_digest']=root
        documents={}
        references=proof.registry_receipt(context,chosen,registry,lambda value,raw:documents.setdefault(value,raw))
        native=next(v for v in references if v['role']=='rbd-api')['native']['amd64']
        self.assertEqual(native['buildx_digest'],root)
        self.assertEqual(native['manifest_digest'],child)
        self.assertIn(root,documents)

    def test_fetch_requires_final_real_parent_and_original_producer_job_keeps_raw_bytes(self):
        context,chosen,registry,_,_,jobs,env=self.registry_fixture()
        with patch.dict(os.environ,env,clear=True):
            value=proof.collect(context,chosen,registry=lambda *a:proof.registry_receipt(context,chosen,registry),jobs=lambda *a:proof.native_jobs(context,chosen,lambda p:{'jobs':jobs}))
        self.assertFalse(value['offline_request_ready']);self.assertIsNone(value['baseline_images'])
        self.assertFalse(value['test_provenance_relabelled'])
        value={'schema_version':2,'kind':'rainbond-normal-release-platform-producer','tag':context['version'],
            'producer':{'run_id':500,'attempt':2,'source_sha':'a'*40},'source_origins':{'rainbond':{'commit':context['sources']['rainbond']}},
            'registry_refs':[{'reference':'docker.io/rainbond/rbd-api:'+context['version']+'@sha256:'+'c'*64}]}
        raw=proof.canonical(value);reference={'schema_version':1,'repository':'goodrain/rainbond','run_id':'500','run_attempt':2,
            'workflow_source':'a'*40,'artifact_id':42,'artifact_name':'release-producer-receipt-2','artifact_digest':'b'*64,
            'file_name':'release-provenance.json','file_sha256':proof.sha(raw),'version':context['version'],'offline_inputs':{'platform':{}}}
        parent={'id':500,'head_sha':'a'*40,'run_attempt':2,'status':'completed','conclusion':'success',
            'repository':{'full_name':'goodrain/rainbond'},'path':'.github/workflows/release.yml','event':'workflow_dispatch','head_branch':'main'}
        aggregate={'id':300,'name':'build / producer-receipt','head_sha':'a'*40,'status':'completed','conclusion':'success'}
        artifact={'name':reference['artifact_name'],'expired':False,'digest':'sha256:'+'b'*64,'workflow_run':{'id':500,'head_sha':'a'*40}}
        def api(path):
            if '/git/ref/tags/'in path:return {'object':{'type':'commit','sha':context['sources']['rainbond']}}
            return {'jobs':[aggregate]} if '/jobs?'in path else artifact if '/artifacts/'in path else parent
        def download(argv):
            if argv[0]=='crane':return ('sha256:'+'c'*64).encode()
            (Path(argv[argv.index('--dir')+1])/'release-provenance.json').write_bytes(raw);return b''
        with tempfile.TemporaryDirectory()as directory:
            result=proof.fetch_reference(proof.encode(reference),context['version'],directory,api,download)
            self.assertEqual((Path(directory)/'release-provenance.json').read_bytes(),raw)
            self.assertEqual(result['producer']['run_id'],500)
            self.assertEqual(json.loads((Path(directory)/'parent-run-final.json').read_bytes())['run_attempt'],2)
            parent['run_attempt']=3
            with self.assertRaisesRegex(ValueError,'rerun all producer jobs'):proof.fetch_reference(proof.encode(reference),context['version'],directory,api,download)
            parent['run_attempt']=2
            parent['conclusion']='failure'
            with self.assertRaises(ValueError):proof.fetch_reference(proof.encode(reference),context['version'],directory,api,download)
            parent['conclusion']='success';artifact['expired']=True
            with self.assertRaises(ValueError):proof.fetch_reference(proof.encode(reference),context['version'],directory,api,download)

    def test_native_cli_context_metadata_record_and_reference(self):
        context,files=fixture()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);env={'PRODUCER_CONTEXT':proof.encode(context),'VERSION':context['version'],'BUILD_WHO':'all',
                'PLATFORMS':'linux/amd64,linux/arm64','RAINBOND_REF':context['sources']['rainbond'],
                'CONSOLE_REF':context['sources']['rainbond-console'],'UI_REF':context['sources']['rainbond-ui'],
                'OPERATOR_REF':context['sources']['rainbond-operator'],'GITHUB_OUTPUT':str(root/'github-output'),
                'GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'2','GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_SHA':'a'*40,
                'BUILDX_DIGEST':'sha256:'+'d'*64,'PRODUCER_ARTIFACT_ID':'42','PRODUCER_ARTIFACT_DIGEST':'b'*64,
                'PRODUCER_ARTIFACT_NAME':'release-producer-receipt-2'}
            for name,raw in files.items():
                p=root/'source'/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(raw)
            p=root/'source/hack/contrib/docker/api/Dockerfile';p.parent.mkdir(parents=True);p.write_bytes(b'FROM scratch\n')
            def cli(command,*args):
                with patch.dict(os.environ,env,clear=True),patch('sys.argv',['release_build_proof.py',command,*args]),\
                     patch.object(proof.subprocess,'check_output',return_value=context['sources']['rainbond']+'\n'),\
                     patch.object(proof,'read_source',side_effect=lambda repo,path,ref:files[path]),\
                     patch.object(proof.platform,'system',return_value='Linux'),patch.object(proof.platform,'machine',return_value='x86_64'):
                    proof.main()
            cli('context','--output',str(root/'context.json'))
            cli('metadata','--context',str(root/'context.json'),'--component','api','--arch','amd64','--root',str(root/'source'),'--output',str(root/'metadata.json'))
            cli('record','--context',str(root/'context.json'),'--metadata',str(root/'metadata.json'),'--output',str(root/'parts'))
            self.assertEqual(len(list((root/'parts').glob('*.json'))),1)
            proof.write(root/'offline-platform-inputs.json',{'platform':{}})
            cli('reference','--context',str(root/'context.json'),'--metadata',str(root/'metadata.json'))
            self.assertIn('producer_ref_ap=',(root/'github-output').read_text())
            env['BUILD_WHO']='region'
            with self.assertRaises(ValueError):cli('context','--output',str(root/'bad.json'))
    def test_context_is_exact_and_test_tags_never_become_formal(self):
        context, _ = fixture()
        encoded = proof.encode(context)
        self.assertLessEqual(set(encoded), set('ABCDEFGHIJKLMNOP'))
        self.assertEqual(proof.decode_context(encoded, context['version']), context)
        with self.assertRaises(ValueError): proof.decode_context(encoded, 'v6.11.2-release')
        context['mode'] = 'test'
        with self.assertRaises(ValueError): proof.decode_context(proof.encode(context), context['version'])
        context['version'] = 'dev-cnb-'+context['snapshot']+'-500.2'
        self.assertEqual(proof.decode_context(proof.encode(context), context['version'])['mode'], 'test')

    def test_native_source_recipe_and_version_bytes_are_read(self):
        context, files = fixture()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, data in files.items():
                p = root / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(data)
            p = root / 'hack/contrib/docker/api/Dockerfile';p.parent.mkdir(parents=True);p.write_bytes(b'FROM scratch\n')
            with patch.object(proof.subprocess, 'check_output', return_value=context['sources']['rainbond'] + '\n'):
                value = proof.metadata(context, 'api', 'amd64', root, read=lambda repo,path,ref: files[path], host=('Linux','x86_64'))
            self.assertEqual(value['source_commit'], context['sources']['rainbond'])
            self.assertEqual(value['online_manifest_sha256'], proof.sha(files['hack/cnb-release/cnb-release.json']))
            self.assertEqual(value['actual_dockerfile_sha256'], proof.sha(b'FROM scratch\n'))
            with patch.object(proof.subprocess, 'check_output', return_value='f' * 40 + '\n'):
                with self.assertRaises(ValueError): proof.metadata(context, 'api', 'amd64', root, host=('Linux','x86_64'))
            with self.assertRaises(ValueError): proof.metadata(context, 'api', 'arm64', root, host=('Linux','x86_64'))

    def test_console_pins_actual_native_ui_chart_and_original_gitee_sdk(self):
        context, files = fixture()
        ui = {'schema_version':1,'component':'ui','architecture':'arm64','run_id':'500','run_attempt':1,
              'workflow_source':'a'*40,'context_sha256':proof.sha(proof.canonical(context)),
              'source_commit':context['sources']['rainbond-ui'],'buildx_digest':'sha256:'+'b'*64}
        env = {'GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'2','GITHUB_SHA':'a'*40,'GITHUB_REPOSITORY':'goodrain/rainbond'}
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'console/utils').mkdir(parents=True)
            (root/'console/utils/cnb_build.py').write_bytes(files['console/utils/cnb_build.py'])
            original=b'FROM ${IMAGE_NAMESPACE}/rainbond-ui:${IMAGE_VERSION} AS ui\nRUN bash scripts/install_openapi_client.sh --no-cache-dir $PYTHONPROXY\nARG VERSION\nRUN git clone --depth=1 -b main https://github.com/goodrain/rainbond-chart /app/ui/rainbond-chart && \\\n    rm -rf /app/ui/rainbond-chart/.git && \\\n    sed -i "s/installVersion: .*/installVersion: $VERSION/" /app/ui/rainbond-chart/values.yaml\n'
            (root/'Dockerfile').write_bytes(original)
            installer=b'GITEE_URL=https://gitee.com/zhangsetsail/appstore-sdk-python/repository/archive/python3.tar.gz\n'
            (root/'scripts').mkdir();(root/'scripts/install_openapi_client.sh').write_bytes(installer)
            from release_source_assets_test import archive
            asset_root=root/'captured-assets';asset_root.mkdir();body=archive()
            for name in ('chart.tar.gz','openapi-client.tar.gz'):(asset_root/name).write_bytes(body)
            descriptor={'schema_version':1,'intent_id':context['intent_id'],'online_manifest_sha256':context['online_manifest_sha256'],
                'lock_sha256':context['lock_sha256'],'console_dockerfile_sha256':proof.sha(original),'console_installer_sha256':proof.sha(installer),
                'materials':{name:{'file':name,'sha256':proof.sha(body),'bytes':len(body),'provider':'github'if name=='chart.tar.gz'else'gitee'}
                    for name in ('chart.tar.gz','openapi-client.tar.gz')}}
            proof.write(asset_root/'source-assets.json',descriptor)
            context['source_assets']={'descriptor_sha256':proof.sha(proof.canonical(descriptor))}
            ui['context_sha256']=proof.sha(proof.canonical(context))
            with patch.dict(proof.os.environ,env,clear=True),patch.object(proof.subprocess,'check_output',return_value=context['sources']['rainbond-console']+'\n'):
                row=proof.metadata(context,'console','arm64',root,ui=ui,read=lambda repo,path,ref:files[path],host=('Linux','aarch64'),assets_root=asset_root)
            self.assertIn(b'@sha256:'+b'b'*64,(root/'.release-proof.Dockerfile').read_bytes())
            self.assertTrue(row['nested_inputs_complete'])
            self.assertEqual((root/'Dockerfile').read_bytes(),original)
            self.assertEqual((root/'.release-inputs/openapi-client.tar.gz').read_bytes(),body)
            self.assertEqual(row['ui_source_commit'],context['sources']['rainbond-ui'])
            self.assertNotIn('appstore-sdk-python',row.get('sources',{}))

    def test_published_ref_count_is_aliases_not_nineteen_roles(self):
        self.assertEqual(len(proof.ROLES),8)
        self.assertEqual(len(proof.published_references('v6.11.1-release')),15)
        self.assertEqual(len({r['role'] for r in proof.published_references('v6.11.1-release')}),8)
        self.assertNotIn('baseline_images',proof.published_references('v6.11.1-release')[0])

    # capability_id: rainbond.release.empty-console-generated-files
    def test_verified_versions_allows_empty_console_generated_files_while_keeping_strict_checks(self):
        context, files = fixture()
        manifest = json.loads(files['hack/cnb-release/cnb-release.json'])
        manifest['console_generated_files'] = {}
        empty_console_raw = proof.canonical(manifest)
        context['online_manifest_sha256'] = proof.sha(empty_console_raw)
        files['hack/cnb-release/cnb-release.json'] = empty_console_raw
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('hack/cnb-release/lock.json', 'hack/cnb-release/cnb-release.json', 'util/constants/cnb_release_generated.go'):
                p = root / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(files[name])
            result = proof.verified_versions(context, 'rainbond', root, read=lambda repo, path, ref: self.fail('unexpected remote read'))
            self.assertEqual(result['online_manifest_sha256'], context['online_manifest_sha256'])
            # Non-empty rainbond generated_files remains strictly required.
            bad_manifest = dict(manifest, generated_files={})
            bad_raw = proof.canonical(bad_manifest)
            bad_context = dict(context, online_manifest_sha256=proof.sha(bad_raw))
            (root / 'hack/cnb-release/cnb-release.json').write_bytes(bad_raw)
            with self.assertRaises(ValueError):
                proof.verified_versions(bad_context, 'rainbond', root, read=lambda repo, path, ref: files[path])
            # Non-dict or missing console_generated_files is still rejected.
            for invalid in (None, [], 'bad'):
                bad_manifest = dict(manifest, console_generated_files=invalid)
                bad_raw = proof.canonical(bad_manifest)
                bad_context = dict(context, online_manifest_sha256=proof.sha(bad_raw))
                (root / 'hack/cnb-release/cnb-release.json').write_bytes(bad_raw)
                with self.assertRaises(ValueError):
                    proof.verified_versions(bad_context, 'rainbond', root, read=lambda repo, path, ref: files[path])
            # Historical non-empty console_generated_files entries are still strictly verified.
            hist_context, hist_files = fixture()
            (root / 'hack/cnb-release/cnb-release.json').write_bytes(hist_files['hack/cnb-release/cnb-release.json'])
            with self.assertRaises(ValueError):
                proof.verified_versions(hist_context, 'rainbond', root, read=lambda repo, path, ref: b'tampered')


if __name__ == '__main__': unittest.main()
