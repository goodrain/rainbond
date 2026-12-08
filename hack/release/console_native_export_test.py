"""Normal producer wiring and capture references; no Docker or candidate execution."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml
import console_native_export as export
import platform_scan_evidence as e


class NativeExportTests(unittest.TestCase):
    def test_failure_site_excludes_stderr_arguments_and_untrusted_frame_names(self):
        import subprocess
        message='PRIVATE-COMMAND-ARGUMENT-CANARY'
        try:
            subprocess.run(['fixture-do-not-execute'])
        except OSError as error:
            error.filename=message
            record=export.failure_site(error)
        self.assertNotIn(message,json.dumps(record))
        self.assertEqual(record['source_frames'],[])
        self.assertEqual(record['exception_type'],'FileNotFoundError')
        try:
            export.output_file('/missing-public-native-output','fixture','amd64')
        except ValueError as error:
            record=export.failure_site(error)
        self.assertTrue(any(r['function']=='output_file'for r in record['source_frames']))
        self.assertNotIn('/missing-public-native-output',json.dumps(record))

    def fixture(self, directory):
        base=Path(directory).resolve();root=base/'source';root.mkdir();control=base/'control';control.mkdir()
        helpers={}
        for family in ('sqlite','util','ncurses','curl','acl'):
            relative='build/'+family+'/build.sh';path=root/relative;path.parent.mkdir(parents=True);path.write_text('reviewed '+family)
            helpers[family]={relative:export.digest(path)}
        (control/'console-os-source-helpers.json').write_text(json.dumps(helpers))
        recipe=root/'Dockerfile';recipe.write_text('ARG PYTHON_BASE=python@sha256:'+ 'a'*64+'\n'+
            '\n'.join('FROM ${PYTHON_BASE} AS '+name for name in ('sqlite-build','util-linux-build','ncurses-build','acl-build'))+'\nFROM scratch\n')
        meta={'component':'console','architecture':'arm64','version':'v6.13.0-release','labels':{'fixture':'exact'},
              'dockerfile':str(recipe),'actual_dockerfile_sha256':export.digest(recipe)}
        env={'VERSION':meta['version'],'IMAGE_VERSION':meta['version']+'-arm64','RELEASE_DESC':'fixture',
             'GH_TOKEN':'$PUBLIC_API_CREDENTIAL','CROSS_REPO_RELEASE_TOKEN':'$CROSS_CREDENTIAL',
             'RAINBOND_ERROR_REPORTING_DSN':'$EXISTING_BUILD_ARGUMENT'}
        return base,root,control,meta,env

    # capability_id: rainbond.release.original-console-native-security-capture
    def test_single_bake_group_preserves_actual_image_recipe_and_exports_original_stages(self):
        with tempfile.TemporaryDirectory()as directory:
            base,root,control,meta,env=self.fixture(directory)
            original=(root/'Dockerfile').read_bytes()
            with patch.object(export,'HERE',control):plan=export.bake_plan(root,meta,base/'work',env)
            self.assertEqual(plan['group']['default']['targets'],['image','evidence'])
            image=plan['target']['image'];capture=plan['target']['evidence']
            self.assertEqual(image['dockerfile'],str(root/'Dockerfile'));self.assertEqual((root/'Dockerfile').read_bytes(),original)
            self.assertTrue(Path(capture['dockerfile']).read_bytes().startswith(original))
            self.assertEqual(capture['target'],'console-security-evidence')
            self.assertEqual(image['platforms'],capture['platforms']);self.assertEqual(image['args'],capture['args'])
            self.assertNotIn('GH_TOKEN',image['args']);self.assertNotIn('CROSS_REPO_RELEASE_TOKEN',image['args'])
            self.assertTrue(all('type=local'not in value for value in image['output']))
            self.assertIn('COPY --from=sqlite-build',export.CAPTURE_STAGE)
            self.assertIn('COPY --from=util-linux-build',export.CAPTURE_STAGE)
            self.assertIn('COPY --from=ncurses-build',export.CAPTURE_STAGE)

    def test_unknown_source_helper_is_rejected_before_creating_build_inputs(self):
        with tempfile.TemporaryDirectory()as directory:
            base,root,control,meta,env=self.fixture(directory)
            (root/'build/sqlite/build.sh').write_text('unreviewed')
            with patch.object(export,'HERE',control),self.assertRaisesRegex(ValueError,'before native build'):
                export.bake_plan(root,meta,base/'work',env)
            self.assertFalse((base/'work').exists())

    def test_original_numeric_job_identity_is_observed_without_identity_or_org_probes(self):
        env={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'500',
             'GITHUB_RUN_ATTEMPT':'2','GITHUB_SHA':'a'*40}
        row={'name':'build / native-console-arm64','id':700,'run_id':500,'run_attempt':2,'head_sha':'a'*40}
        with patch.object(export.platform,'system',return_value='Linux'),patch.object(export.platform,'machine',return_value='aarch64'),\
             patch.object(export.producer,'github',return_value={'jobs':[row]})as api:
            identity,job=export.original_job(env,'arm64')
            self.assertEqual(job,700);self.assertEqual(identity['attempt'],2)
            self.assertEqual(api.call_args.args[0],'repos/goodrain/rainbond/actions/runs/500/attempts/2/jobs?per_page=100&page=1')
        with patch.object(export.platform,'system',return_value='Linux'),patch.object(export.platform,'machine',return_value='aarch64'),\
             patch.object(export.producer,'github',return_value={'jobs':[]}):
            with self.assertRaises(ValueError):export.original_job(env,'arm64')

    def test_bind_real_file_hashes_and_attach_without_relabelling_the_native_metadata(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);work=root/'console-native-security-arm64';captures=work/'captures';captures.mkdir(parents=True)
            names=['sqlite-build.json','util-build.json','ncurses-build.json','acl-build.json','final-runtime.json','static-scope.json']
            for name in names:export.write(captures/name,{'synthetic_fixture':name})
            descriptor={'producer':{'repository':'goodrain/rainbond','run_id':500,'attempt':2,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'},
                        'job_id':700,'subject':{'architecture':'arm64'},'source_tree':'b'*40,'original_dockerfile_sha256':'c'*64,
                        'actual_dockerfile_sha256':'d'*64,'capture_recipe_sha256':'e'*64,
                        'capture_files':{name:{'sha256':export.digest(captures/name),'size':(captures/name).stat().st_size}for name in names}}
            export.write(work/'descriptor.json',descriptor)
            env={'GITHUB_REPOSITORY':'goodrain/rainbond','GITHUB_RUN_ID':'500','GITHUB_RUN_ATTEMPT':'2',
                 'OS_CAPTURE_ARTIFACT_ID':'900','OS_CAPTURE_ARTIFACT_NAME':'original-captures','RUNNER_TEMP':str(root),
                 'OS_ENVELOPE_ARTIFACT_ID':'901','OS_ENVELOPE_ARTIFACT_NAME':'original-envelope'}
            export.bind(work,env);envelope=work/'envelope/console-os-evidence-arm64.json'
            value=json.loads(envelope.read_bytes())
            self.assertEqual(value['producer'],descriptor['producer']);self.assertEqual(value['job_id'],700)
            for ref in [*value['build_records'].values(),value['final_runtime'],value['static_scope']]:
                self.assertEqual(ref['attempt'],2);self.assertEqual(ref['artifact_id'],900)
                self.assertEqual(ref['sha256'],export.digest(captures/ref['file']))
            metadata=root/'metadata.json';original={'component':'console','architecture':'arm64','source_commit':'f'*40,
                                                    'original_dockerfile_sha256':'c'*64,'actual_dockerfile_sha256':'d'*64}
            export.write(metadata,original)
            with patch.dict(os.environ,env,clear=True),patch('sys.argv',['console_native_export.py','attach','--metadata',str(metadata),'--work',str(work)]):export.main()
            attached=json.loads(metadata.read_bytes());ref=attached.pop('console_os_evidence')
            self.assertEqual(attached,original);self.assertEqual(ref['artifact_id'],901);self.assertEqual(ref['sha256'],export.digest(envelope))
            (captures/'sqlite-build.json').write_bytes(b'changed after upload')
            with self.assertRaises(ValueError):export.bind(work,env)

    def test_cleanup_cannot_follow_a_symlink_or_delete_another_runner_directory(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);keep=root/'other';keep.mkdir();(keep/'keep').write_text('preserve')
            link=root/'console-native-security-arm64';link.symlink_to(keep,target_is_directory=True)
            for path in (keep,link):
                with patch.dict(os.environ,{'RUNNER_TEMP':str(root)},clear=True),\
                     patch('sys.argv',['console_native_export.py','cleanup','--work',str(path)]),self.assertRaises(ValueError):export.main()
            self.assertTrue((keep/'keep').is_file())

    def test_build_command_really_writes_every_declared_capture_without_shipping_bake_arguments(self):
        import console_native_runtime
        import console_curl_evidence
        import console_acl_evidence
        with tempfile.TemporaryDirectory()as directory:
            base,root,control,meta,env=self.fixture(directory);meta.update(source_commit='f'*40,original_dockerfile_sha256='c'*64)
            metadata=base/'metadata.json';export.write(metadata,meta);work=base/'console-native-security-arm64'
            env['GITHUB_OUTPUT']=str(base/'output')
            identity={'repository':'goodrain/rainbond','run_id':500,'attempt':1,'source_sha':'a'*40,'workflow_path':'.github/workflows/release.yml'}
            binary=b'\x7fELF\x02\x01\x01'+b'\0'*11+(183).to_bytes(2,'little')+b'fixture'
            checksum=e.sha(binary)
            def run(argv,**kwargs):
                args=[str(x)for x in argv]
                if args[:3]==['docker','buildx','bake']:
                    # Buildx also writes buildkit.json beside the exports directory.
                    # Authorize this exclusive workspace, never its parent or all paths.
                    self.assertIn('--allow=fs.write='+str(work),args)
                    self.assertNotIn('--allow=fs.write='+str(base),args)
                    self.assertNotIn('--allow=fs.write=*',args)
                    plan=json.loads((work/'bake.json').read_bytes());self.assertEqual(plan['target']['image']['args']['RAINBOND_ERROR_REPORTING_DSN'],'$EXISTING_BUILD_ARGUMENT')
                    export.write(work/'buildkit.json',{'image':{'containerimage.digest':'sha256:'+'a'*64,'containerimage.config.digest':'sha256:'+'b'*64}})
                    for name in ('sqlite/lib/libsqlite3.so.fixture','sqlite/bin/sqlite3','util/libmount.so.1.1.0','util/nsenter','util/unshare','ncurses/infocmp','acl/libacl/libacl.so.1.2.2400','acl/tar','acl/cp'):
                        path=work/'exports'/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(binary)
                    export.write(work/'exports/sqlite/identity/source-identity.json',{'build':{'library_filename':'libsqlite3.so.fixture','shared_library_sha256':checksum,'cli_sha256':checksum}})
                    export.write(work/'exports/util/build-record.json',{'artifacts':{name:{'sha256':checksum}for name in('libmount.so.1.1.0','nsenter','unshare')}})
                    export.write(work/'exports/ncurses/build-record.json',{'fixed_ELF':{'sha256':checksum}})
                    return b''
                if args[:3]==['docker','image','inspect']:return json.dumps([{'Id':'sha256:'+'b'*64,'Architecture':'arm64','Os':'linux'}]).encode()
                if args[0]=='git':return ('e'*40+'\n').encode()
                self.assertEqual(args[:2],['docker','pull']);return b''
            with patch.object(export,'HERE',control),patch.object(export,'original_job',return_value=(identity,700)),\
                 patch.object(export,'command',side_effect=run),patch.object(export,'util_source_files',return_value={'synthetic-source-file':'f'*64}),patch.object(console_native_runtime,'collect',return_value=({'synthetic_runtime_fixture':True},{'synthetic_scope_fixture':True})),\
                 patch.object(console_acl_evidence,'build_capture',return_value={'record':{'fixture':'original-acl-capture'},'record_sha256':'a'*64}),\
                 patch.object(console_curl_evidence,'capture',return_value=({'synthetic_curl_fixture':True},[{'path':'usr/bin/curl','sha256':checksum,'size':len(binary),'ELF_class':2,'ELF_machine':183}])):
                export.build(root,metadata,work,env)
            self.assertEqual({p.name for p in(work/'captures').iterdir()}, {'sqlite-build.json','util-build.json','ncurses-build.json','curl-build.json','acl-build.json','final-runtime.json','static-scope.json'})
            self.assertFalse((work/'bake.json').exists())
            self.assertIn('digest=sha256:'+'a'*64,(base/'output').read_text())
            self.assertNotIn('$EXISTING_BUILD_ARGUMENT',''.join(p.read_text()for p in(work/'captures').iterdir()))

    def test_workflow_exports_and_binds_before_original_native_part_and_cleans_always(self):
        root=Path(__file__).resolve().parents[2]
        steps=yaml.safe_load((root/'.github/workflows/release-v6.yml').read_text())['jobs']['rainbond-allinone']['steps']
        def index(name):return next(i for i,s in enumerate(steps)if s.get('id')==name)
        self.assertLess(index('native-build'),index('os-captures'));self.assertLess(index('os-captures'),index('os-envelope'))
        self.assertLess(index('os-envelope'),index('native-proof'))
        for name in ('os-captures','os-envelope'):
            self.assertTrue(steps[index(name)]['with']['path'].endswith('/*.json'))
            self.assertNotIn('/exports/',steps[index(name)]['with']['path'])
        attach=next(s for s in steps if 'console_native_export.py attach'in s.get('run',''))
        self.assertIn('steps.os-envelope.outputs.artifact-id',attach['env']['OS_ENVELOPE_ARTIFACT_ID'])
        clean=next(s for s in steps if 'console_native_export.py cleanup'in s.get('run',''))
        self.assertIn('always()',clean['if'])
        self.assertIn("inputs.producer_context == ''",steps[index('build')]['if'])


if __name__=='__main__':unittest.main()
