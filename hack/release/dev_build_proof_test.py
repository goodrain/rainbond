import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch
import copy
import json
import tempfile
import os
import base64
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('dev_build_proof', Path(__file__).with_name('dev_build_proof.py'))
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


class ExactDevBuildTests(unittest.TestCase):
    def test_cli_resolve_actual_metadata_record_and_complete_provenance(self):
        env, refs, data = self.fixture()
        env.update(INPUT_BUILD_WHO='region', INPUT_BRANCH='1' * 40, OUTPUT_IMAGE_DIGEST='sha256:' + 'e' * 64)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env['GITHUB_OUTPUT'] = str(root / 'github-output')
            for name, value in data.items():
                path = root / 'source' / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(value)
            def cli(command, *args):
                with patch('sys.argv', ['dev_build_proof.py', command, *args]), patch.dict(os.environ, env, clear=True), \
                     patch.object(build, 'gh', side_effect=lambda path: {'sha': path.rsplit('/', 1)[-1]}), \
                     patch.object(build.subprocess, 'check_output', return_value='1' * 40 + '\n'), \
                     patch.object(build.subprocess, 'run', return_value=SimpleNamespace(returncode=0)):
                    build.main()
            cli('resolve', '--output', str(root / 'refs.json'))
            for component in build.REGION:
                path = root / 'source/hack/contrib/docker' / component / 'Dockerfile'
                path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b'FROM scratch\n')
                cli('metadata', '--refs', str(root / 'refs.json'), '--root', str(root / 'source'),
                    '--component', component, '--output', str(root / 'metadata.json'))
                cli('record', '--metadata', str(root / 'metadata.json'), '--output', str(root / 'parts' / ('dev-build-' + component + '.json')))
            cli('combine', '--refs', str(root / 'refs.json'), '--parts', str(root / 'parts'), '--output', str(root / 'proof.json'))
            proof = json.loads((root / 'proof.json').read_bytes())
            self.assertEqual(set(proof['components']), build.REGION)
            self.assertIn('labels<<CNB_LABELS', (root / 'github-output').read_text())
            env['OUTPUT_IMAGE_DIGEST'] = ''
            with self.assertRaises(ValueError):
                cli('record', '--metadata', str(root / 'metadata.json'), '--output', str(root / 'bad.json'))

    def test_any_new_context_field_requires_the_complete_exact_strict_request(self):
        manual = {'INPUT_BUILD_WHO': 'region', 'INPUT_BRANCH': '1' * 40,
                  'INPUT_DEV_TAG': 'dev-partial', 'INPUT_UNIT_TEST': 'true'}
        strict = {'INPUT_RAINBOND_REF': '1' * 40, 'INPUT_REQUEST_ID': 'a' * 64,
                  'INPUT_MANIFEST_SHA256': 'b' * 64, 'INPUT_LOCK_SHA256': 'c' * 64}
        def unexpected_lookup(path):
            raise AssertionError('partial strict context must be rejected before source lookup')
        for name, value in strict.items():
            with self.subTest(single_field=name), self.assertRaises(ValueError):
                build.resolve({**manual, name: value}, unexpected_lookup)
        complete = {**manual, **strict}
        resolved = build.resolve(complete, lambda path: {'sha': path.rsplit('/', 1)[-1]})
        self.assertTrue(resolved['strict'])
        self.assertEqual(resolved['rainbond'], strict['INPUT_RAINBOND_REF'])
        for name, value in (('INPUT_RAINBOND_REF', ''), ('INPUT_RAINBOND_REF', '1' * 64),
                            ('INPUT_RAINBOND_REF', '2' * 40), ('INPUT_REQUEST_ID', 'a' * 40),
                            ('INPUT_MANIFEST_SHA256', 'b' * 40), ('INPUT_LOCK_SHA256', 'c' * 40)):
            with self.subTest(invalid_field=name, value=value), self.assertRaises(ValueError):
                build.resolve({**complete, name: value}, unexpected_lookup)

    def test_api_reader_is_fixed_to_known_sources_and_validates_real_blob_identity(self):
        with patch.object(build.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=b'{"sha":"test"}')):
            self.assertEqual(build.gh('repos/goodrain/rainbond/commits/main'), {'sha': 'test'})
        for value in ['https://elsewhere.invalid', 'repos/other/repo', 'repos/goodrain/../x']:
            with self.assertRaises(ValueError):
                build.gh(value)
        with patch.object(build, 'gh', return_value={'type': 'file', 'encoding': 'base64', 'size': 3,
                                                     'content': base64.b64encode(b'raw').decode()}):
            self.assertEqual(build.read_source('goodrain/rainbond', 'hack/cnb-release/lock.json', '1' * 40), b'raw')
        with self.assertRaises(ValueError):
            build.read_source('other/repo', 'x', '1' * 40)

    def fixture(self):
        env = {'INPUT_BUILD_WHO': 'console', 'INPUT_BRANCH': '2' * 40, 'INPUT_UI_BRANCH': '3' * 40,
               'INPUT_RAINBOND_REF': '1' * 40, 'INPUT_DEV_TAG': 'dev-test', 'INPUT_REQUEST_ID': 'a' * 64,
               'INPUT_UNIT_TEST': 'true', 'GITHUB_RUN_ID': '100', 'GITHUB_RUN_ATTEMPT': '2',
               'GITHUB_SHA': '4' * 40, 'GITHUB_WORKFLOW_SHA': '4' * 40}
        generated, console = b'catalog\n', b'defaults\n'
        lock = b'{"snapshot":"aaaa"}\n'
        manifest = build.canonical({'lock_sha256': build.sha(lock),
            'generated_files': {'util/constants/cnb_release_generated.go': build.sha(generated)},
            'console_generated_files': {'console/utils/cnb_build.py': build.sha(console)}})
        env.update(INPUT_MANIFEST_SHA256=build.sha(manifest), INPUT_LOCK_SHA256=build.sha(lock))
        refs = build.resolve(env, lambda path: {'sha': path.rsplit('/', 1)[-1]})
        data = {'hack/cnb-release/cnb-release.json': manifest, 'hack/cnb-release/lock.json': lock,
                'util/constants/cnb_release_generated.go': generated, 'console/utils/cnb_build.py': console}
        return env, refs, data

    def recorded_fixture(self, directory, who='region', attempt=2):
        """Use real metadata and record CLI; only Git HEAD and Buildx are fixtures."""
        env, _, data = self.fixture()
        env.update(INPUT_BUILD_WHO=who, GITHUB_RUN_ATTEMPT=str(attempt))
        if who=='region':env.update(INPUT_BRANCH='1'*40, INPUT_UI_BRANCH='')
        refs=build.resolve(env,lambda path:{'sha':path.rsplit('/',1)[-1]})
        directory=Path(directory);directory.mkdir(parents=True)
        env['GITHUB_OUTPUT']=str(directory/'github-output')
        components=sorted(build.REGION)if who=='region'else['ui','console']
        records=[];ui=None
        for component in components:
            root=directory/component;root.mkdir()
            for name,raw in data.items():
                path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(raw)
            role='rainbond'if component in build.REGION else component
            recipe=root/('hack/contrib/docker/'+component+'/Dockerfile'if role=='rainbond'else'Dockerfile')
            recipe.parent.mkdir(parents=True,exist_ok=True)
            recipe.write_bytes(b'FROM ${IMAGE_NAMESPACE}/rainbond-ui:${IMAGE_VERSION} AS ui\n'if component=='console'else b'FROM scratch\n')
            with patch.object(build.subprocess,'check_output',return_value=refs[role]+'\n'):
                metadata=build.metadata(env,refs,component,root,ui,lambda repo,path,source:data[path])
            metadata_file=directory/(component+'-metadata.json');build.write(metadata_file,metadata)
            output=directory/('dev-build-'+component+'.json')
            actual={**env,'OUTPUT_IMAGE_DIGEST':'sha256:'+build.sha((component+str(attempt)).encode())}
            with patch.dict(os.environ,actual,clear=True),patch('sys.argv',['dev_build_proof.py','record','--metadata',str(metadata_file),'--output',str(output)]):
                build.main()
            record=json.loads(output.read_bytes());records.append(record)
            if component=='ui':ui=record
        return env,refs,records

    def test_console_rebuild_uses_actual_checkout_actual_files_and_digest_pinned_ui(self):
        env, refs, data = self.fixture()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _,_,records=self.recorded_fixture(root/'producer','console')
            ui=next(row for row in records if row['component']=='ui')
            (root / 'console/utils').mkdir(parents=True)
            (root / 'console/utils/cnb_build.py').write_bytes(data['console/utils/cnb_build.py'])
            (root / 'Dockerfile').write_bytes(b'FROM ${IMAGE_NAMESPACE}/rainbond-ui:${IMAGE_VERSION} AS ui\n')
            with patch.object(build.subprocess, 'check_output', return_value='2' * 40 + '\n'):
                value = build.metadata(env, refs, 'console', root, ui, lambda repo, path, source: data[path])
                self.assertEqual(value['sources'], {'console': '2' * 40, 'ui': '3' * 40})
                self.assertIn(('@'+ui['digest']).encode(), (root / '.cnb-dev-Dockerfile').read_bytes())
                self.assertEqual(value['labels']['io.rainbond.cnb.manifest-sha256'], env['INPUT_MANIFEST_SHA256'])
                with self.assertRaises(ValueError):
                    build.metadata(env, refs, 'console', root, dict(ui, run_attempt=3), lambda *a: data[a[1]])
                reused = build.metadata(env, refs, 'console', root, dict(ui, run_attempt=1), lambda *a: data[a[1]])
                self.assertEqual(reused['labels']['io.rainbond.ui.digest'], ui['digest'])
                (root / 'console/utils/cnb_build.py').write_bytes(b'changed')
                with self.assertRaises(ValueError):
                    build.metadata(env, refs, 'console', root, ui, lambda *a: data[a[1]])
            with patch.object(build.subprocess, 'check_output', return_value='9' * 40 + '\n'):
                with self.assertRaises(ValueError):
                    build.metadata(env, refs, 'console', root, ui, lambda *a: data[a[1]])

    def test_region_versions_come_from_checkout_and_linked_files_are_rejected(self):
        env, refs, data = self.fixture()
        env.update(INPUT_BUILD_WHO='region', INPUT_BRANCH='1' * 40)
        refs = build.resolve(env, lambda path: {'sha': path.rsplit('/', 1)[-1]})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, raw in data.items():
                p = root / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(raw)
            (root / 'hack/contrib/docker/api').mkdir(parents=True)
            (root / 'hack/contrib/docker/api/Dockerfile').write_bytes(b'FROM scratch\n')
            with patch.object(build.subprocess, 'check_output', return_value='1' * 40 + '\n'):
                value = build.metadata(env, refs, 'api', root)
                self.assertEqual(value['lock_sha256'], env['INPUT_LOCK_SHA256'])
            target = root / 'util/constants/cnb_release_generated.go'
            target.unlink(); target.symlink_to(root / 'hack/cnb-release/lock.json')
            with self.assertRaises(ValueError):
                build.versions(env, refs, 'rainbond', root)

    def test_complete_provenance_requires_all_original_region_outputs_and_one_producer(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);env,refs,rows=self.recorded_fixture(root/'current')
            _,_,old=self.recorded_fixture(root/'old',attempt=1)
            result=build.combine(rows,refs,env)
            self.assertEqual(set(result['components']),build.REGION)
            reused=build.combine([old[0]]+rows[1:],refs,env)
            self.assertEqual(reused['components'][rows[0]['component']]['run_attempt'],1)
            self.assertEqual(reused['run_attempt'],2)
            for bad in [rows[:-1],rows+rows[:1],[dict(rows[0],run_attempt=3)]+rows[1:]]:
                with self.assertRaises(ValueError):build.combine(bad,refs,env)

    # capability_id: rainbond.release.strict-dev-producer-consistency
    def test_strict_combination_rejects_wrong_image_hashes_labels_and_source_in_every_part(self):
        with tempfile.TemporaryDirectory()as directory:
            env,refs,rows=self.recorded_fixture(Path(directory)/'source')
            mutations={
                'foreign-image':lambda row:row.update(image='docker.io/other/rbd-api:dev-test'),
                'wrong-tag':lambda row:row.update(image=row['image'].replace(':dev-test',':dev-other')),
                'manifest':lambda row:row.update(manifest_sha256='f'*64),
                'lock':lambda row:row.update(lock_sha256=None),
                'output-digest':lambda row:row.update(digest=None),
                'revision':lambda row:row['labels'].update({'org.opencontainers.image.revision':'f'*40}),
                'source-label':lambda row:row['labels'].update({'org.opencontainers.image.source':'https://github.com/other/rainbond'}),
                'request-label':lambda row:row['labels'].update({'io.rainbond.cnb.request-id':'f'*64}),
                'manifest-label':lambda row:row['labels'].update({'io.rainbond.cnb.manifest-sha256':'f'*64}),
                'lock-label':lambda row:row['labels'].update({'io.rainbond.cnb.lock-sha256':'f'*64}),
                'source':lambda row:row['sources'].update(rainbond='f'*40),
                'extra-source':lambda row:row['sources'].update(operator='f'*40),
                'original-recipe':lambda row:row.update(original_dockerfile_sha256='bad'),
                'actual-recipe':lambda row:row.update(actual_dockerfile_sha256=None),
                'producer-run':lambda row:row.update(run_id='999'),
                'workflow-source':lambda row:row.update(workflow_source='f'*40),
                'producer-request':lambda row:row.update(request_id='f'*64),
            }
            self.assertEqual(set(build.combine(rows,refs,env)['components']),build.REGION)
            for name,mutate in mutations.items():
                with self.subTest(case=name):
                    changed=copy.deepcopy(rows);mutate(changed[0])
                    with self.assertRaises(ValueError):build.combine(changed,refs,env)

    def test_strict_history_cannot_hide_an_invalid_old_part_behind_a_newer_producer(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);env,refs,current=self.recorded_fixture(root/'current')
            _,_,old=self.recorded_fixture(root/'old',attempt=1)
            self.assertEqual(build.combine([old[0],*current],refs,env)['producer_history'][0]['run_attempt'],1)
            old[0]['image']='registry.invalid/rbd-api:dev-test'
            with self.assertRaises(ValueError):build.combine([old[0],*current],refs,env)

    def test_console_ui_metadata_must_link_an_actual_same_request_ui_output(self):
        with tempfile.TemporaryDirectory()as directory:
            env,refs,rows=self.recorded_fixture(Path(directory)/'source','console')
            ui,console=rows
            expected='docker.io/rainbond/rainbond-ui@'+ui['digest']
            self.assertEqual(console.get('ui_image'),expected)
            self.assertEqual(build.combine(rows,refs,env)['components']['console']['ui_image'],expected)
            changes={
                'ui-image':lambda rs:rs[1].update(ui_image='docker.io/other/rainbond-ui@'+rs[0]['digest']),
                'ui-digest':lambda rs:rs[1]['labels'].update({'io.rainbond.ui.digest':'sha256:'+'f'*64}),
                'ui-revision':lambda rs:rs[1]['labels'].update({'io.rainbond.ui.revision':'f'*40}),
                'unrelated-output':lambda rs:rs[0].update(digest='sha256:'+'f'*64),
                'foreign-ui':lambda rs:rs[0].update(image='docker.io/other/rainbond-ui:dev-test'),
            }
            for name,mutate in changes.items():
                with self.subTest(case=name):
                    changed=copy.deepcopy(rows);mutate(changed)
                    with self.assertRaises(ValueError):build.combine(changed,refs,env)

    def test_console_can_keep_its_actual_earlier_ui_producer_without_relabelling_attempts(self):
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory);env,refs,current=self.recorded_fixture(root/'current','console')
            _,_,old=self.recorded_fixture(root/'old','console',attempt=1)
            result=build.combine([old[0],current[0],old[1]],refs,env)
            self.assertEqual(result['components']['console']['run_attempt'],1)
            self.assertEqual(result['components']['ui']['run_attempt'],2)
            self.assertEqual(result['components']['console']['ui_image'],'docker.io/rainbond/rainbond-ui@'+old[0]['digest'])
            self.assertEqual(result['producer_history'],[old[0],current[0],old[1]])
            with self.assertRaises(ValueError):build.combine([current[0],old[1]],refs,env)
            future=copy.deepcopy([current[0],old[1]])
            future[1]['labels']['io.rainbond.ui.digest']=future[0]['digest']
            future[1]['ui_image']='docker.io/rainbond/rainbond-ui@'+future[0]['digest']
            with self.assertRaises(ValueError):build.combine(future,refs,env)

    def test_manual_combination_does_not_require_new_strict_fields(self):
        env={'INPUT_BUILD_WHO':'operator','INPUT_BRANCH':'feature/a','INPUT_DEV_TAG':'dev-manual',
             'GITHUB_RUN_ID':'100','GITHUB_RUN_ATTEMPT':'2','GITHUB_SHA':'4'*40,'GITHUB_WORKFLOW_SHA':'4'*40}
        refs=build.resolve(env,lambda path:{'sha':'5'*40})
        row={'schema_version':1,'component':'operator','run_id':'100','run_attempt':1,'workflow_source':'4'*40,
             'request_id':'','sources':{'operator':'5'*40},'digest':'sha256:'+'e'*64}
        self.assertEqual(build.combine([row],refs,env)['components']['operator'],row)

    def test_manual_operator_and_optional_ui_retain_branch_inputs_without_fallback(self):
        env = {'INPUT_BUILD_WHO': 'operator', 'INPUT_BRANCH': 'feature/a', 'INPUT_DEV_TAG': 'dev-manual'}
        refs = build.resolve(env, lambda path: {'sha': '5' * 40})
        self.assertEqual(refs['operator'], '5' * 40)
        self.assertFalse(refs['strict'])
        env.update(INPUT_BUILD_WHO='console')
        refs = build.resolve(env, lambda path: {'sha': '6' * 40})
        self.assertEqual(refs['console'], '6' * 40)
        self.assertEqual(refs['ui'], '')

    def test_missing_manual_branch_is_rejected_without_main_fallback(self):
        def missing(*args):
            raise ValueError('not found')
        with self.assertRaises(ValueError):
            build.resolve({'INPUT_BUILD_WHO': 'region', 'INPUT_BRANCH': 'feature/missing', 'INPUT_DEV_TAG': 'dev-test'}, missing)

    def test_automatic_console_resolves_exact_three_sources_and_cannot_reuse_old_ui(self):
        env = {'INPUT_BUILD_WHO': 'console', 'INPUT_BRANCH': '2' * 40, 'INPUT_UI_BRANCH': '3' * 40,
               'INPUT_RAINBOND_REF': '1' * 40, 'INPUT_DEV_TAG': 'dev-test', 'INPUT_REQUEST_ID': 'a' * 64,
               'INPUT_MANIFEST_SHA256': 'b' * 64, 'INPUT_LOCK_SHA256': 'c' * 64, 'INPUT_UNIT_TEST': 'true'}
        def github(path):
            return {'sha': path.rsplit('/', 1)[-1]}
        result = build.resolve(env, github)
        self.assertEqual(result['rainbond'], '1' * 40)
        self.assertEqual(result['console'], '2' * 40)
        self.assertEqual(result['ui'], '3' * 40)
        with self.assertRaises(ValueError):
            build.resolve(dict(env, INPUT_UI_BRANCH=''), github)
        with self.assertRaises(ValueError):
            build.resolve(dict(env, INPUT_BRANCH='main'), github)
        with self.assertRaises(ValueError):
            build.resolve(dict(env, INPUT_UNIT_TEST='false'), github)

    # capability_id: rainbond.release.empty-console-generated-files
    def test_versions_allows_empty_console_generated_files_and_keeps_strict_rainbond_and_historical_checks(self):
        env, refs, data = self.fixture()
        manifest = json.loads(data['hack/cnb-release/cnb-release.json'])
        manifest['console_generated_files'] = {}
        empty_raw = build.canonical(manifest)
        env['INPUT_MANIFEST_SHA256'] = build.sha(empty_raw)
        data['hack/cnb-release/cnb-release.json'] = empty_raw
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = build.versions(env, refs, 'console', root, read=lambda repo, path, ref: data[path])
            self.assertEqual(result['manifest_sha256'], env['INPUT_MANIFEST_SHA256'])
            # Empty rainbond generated_files is still rejected.
            bad_manifest = dict(manifest, generated_files={})
            bad_raw = build.canonical(bad_manifest)
            bad_env = dict(env, INPUT_MANIFEST_SHA256=build.sha(bad_raw))
            bad_data = dict(data, **{'hack/cnb-release/cnb-release.json': bad_raw})
            with self.assertRaises(ValueError):
                build.versions(bad_env, refs, 'console', root, read=lambda repo, path, ref: bad_data[path])
            # Non-dict console_generated_files is still rejected.
            bad_manifest = dict(manifest, console_generated_files=None)
            bad_raw = build.canonical(bad_manifest)
            bad_env = dict(env, INPUT_MANIFEST_SHA256=build.sha(bad_raw))
            bad_data = dict(data, **{'hack/cnb-release/cnb-release.json': bad_raw})
            with self.assertRaises(ValueError):
                build.versions(bad_env, refs, 'console', root, read=lambda repo, path, ref: bad_data[path])


if __name__ == '__main__':
    unittest.main()
