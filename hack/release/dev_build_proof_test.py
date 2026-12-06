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
               'INPUT_UNIT_TEST': 'true', 'GITHUB_RUN_ID': '100', 'GITHUB_RUN_ATTEMPT': '2', 'GITHUB_SHA': '4' * 40}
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

    def test_console_rebuild_uses_actual_checkout_actual_files_and_digest_pinned_ui(self):
        env, refs, data = self.fixture()
        ui = {'schema_version': 1, 'component': 'ui', 'sources': {'ui': '3' * 40},
              'run_id': '100', 'run_attempt': 2, 'workflow_source': '4' * 40,
              'request_id': 'a' * 64, 'digest': 'sha256:' + 'e' * 64}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'console/utils').mkdir(parents=True)
            (root / 'console/utils/cnb_build.py').write_bytes(data['console/utils/cnb_build.py'])
            (root / 'Dockerfile').write_bytes(b'FROM ${IMAGE_NAMESPACE}/rainbond-ui:${IMAGE_VERSION} AS ui\n')
            with patch.object(build.subprocess, 'check_output', return_value='2' * 40 + '\n'):
                value = build.metadata(env, refs, 'console', root, ui, lambda repo, path, source: data[path])
                self.assertEqual(value['sources'], {'console': '2' * 40, 'ui': '3' * 40})
                self.assertIn(b'@sha256:' + b'e' * 64, (root / '.cnb-dev-Dockerfile').read_bytes())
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
        env, refs, _ = self.fixture()
        env.update(INPUT_BUILD_WHO='region', INPUT_BRANCH='1' * 40)
        refs = build.resolve(env, lambda path: {'sha': path.rsplit('/', 1)[-1]})
        rows = [{'schema_version': 1, 'component': name, 'run_id': '100', 'run_attempt': 2,
                 'workflow_source': '4' * 40, 'request_id': 'a' * 64,
                 'sources': {'rainbond': '1' * 40}, 'digest': 'sha256:' + 'e' * 64} for name in build.REGION]
        result = build.combine(rows, refs, env)
        self.assertEqual(set(result['components']), build.REGION)
        reused = build.combine([dict(rows[0], run_attempt=1)] + rows[1:], refs, env)
        self.assertEqual(reused['components'][rows[0]['component']]['run_attempt'], 1)
        self.assertEqual(reused['run_attempt'], 2)
        for bad in [rows[:-1], rows + rows[:1], [dict(rows[0], run_attempt=3)] + rows[1:]]:
            with self.assertRaises(ValueError):
                build.combine(bad, refs, env)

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


if __name__ == '__main__':
    unittest.main()
