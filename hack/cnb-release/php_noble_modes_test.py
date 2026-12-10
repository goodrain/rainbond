"""Every shared Noble PHP version must cover each supported launch mode."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import selectable_smoke as matrix
import selectable_smoke_test as legacy

MODES = {'php-nginx': 'nginx', 'php-httpd': 'httpd', 'php-server': 'php-server', 'php-procfile': 'php-server'}
CONFIG = 'sha256:' + 'f' * 64


# capability_id: rainbond.release.php-noble-startup-matrix
class PHPStartupModesTests(unittest.TestCase):
    def manifest(self):
        manifest = legacy.SelectableSmokeTests().manifest()
        for alias, role in (('php_builder', 'builder'), ('php_run', 'run')):
            manifest['images'][alias] = manifest['images'][role]
            manifest['image_architectures'][alias] = ['amd64', 'arm64']
        manifest['language_architectures']['php'] = ['amd64', 'arm64']
        for artifact in manifest['artifacts']:
            if artifact['id'] == 'php': artifact['architectures'] = ['amd64', 'arm64']
        return manifest

    def test_each_php_ui_choice_requires_all_four_modes_on_each_declared_architecture(self):
        manifest = self.manifest(); frozen = copy.deepcopy(manifest)
        for arch in ('amd64', 'arm64'):
            plan = matrix.matrix(manifest, arch)
            php = [case for case in plan['cases'] if case['language'] == 'php']
            self.assertEqual({(case['requested_version'], case['fixture']) for case in php},
                             {(choice['version'], mode) for choice in manifest['languages']['php'] for mode in MODES})
            self.assertEqual(len(php), 8)
            self.assertFalse(plan['unsupported'])
        self.assertEqual(manifest, frozen)
        old = legacy.SelectableSmokeTests().manifest()
        self.assertEqual({case['fixture'] for case in matrix.matrix(old, 'amd64')['cases'] if case['language'] == 'php'}, {'php'})
        self.assertFalse(any(case['language'] == 'php' for case in matrix.matrix(old, 'arm64')['cases']))

    def test_render_retains_composer_fixture_and_selects_server_or_user_procfile(self):
        manifest = self.manifest()
        for case in matrix.matrix(manifest, 'amd64')['cases']:
            if case['language'] != 'php': continue
            with self.subTest(fixture=case['fixture'], version=case['requested_version']):
                files, env = matrix.render(manifest, case)
                self.assertEqual(env['BP_PHP_SERVER'], MODES[case['fixture']])
                self.assertEqual(env['BP_PHP_VERSION'], case['requested_version'] + '.*')
                self.assertIn('PHP_VERSION', files['index.php'])
                self.assertIn('php_uname', files['index.php'])
                self.assertEqual(json.loads(files['composer.json'])['require'], {})
                self.assertEqual(json.loads(files['composer.lock'])['packages'], [])
                if case['fixture'] == 'php-procfile': self.assertEqual(files['Procfile'], 'web: php index.php\n')
                else: self.assertNotIn('Procfile', files)

    def test_real_command_boundaries_use_http_for_servers_and_launch_config_for_procfile(self):
        manifest = self.manifest()
        plan = matrix.matrix(manifest, 'amd64')
        plan['cases'] = [case for case in plan['cases'] if case['language'] == 'php']
        active = {}; builds = []; launches = []; scans = []
        def marker(): return 'cnb-smoke\ncnb-smoke-runtime:' + json.dumps({'version': active['case']['sdk_version'], 'architecture': 'amd64'})
        def execute(command):
            if command[:2] == ['pack', 'build']:
                image = command[2]; builds.append(image)
                mode = next(mode for mode in MODES if image.startswith('cnb-smoke-' + mode + ':'))
                selected = next(value.split('=', 1)[1].removesuffix('.*') for value in command if value.startswith('BP_PHP_VERSION='))
                active['case'] = next(case for case in plan['cases'] if case['fixture'] == mode and case['requested_version'] == selected)
                root = Path(command[command.index('--path') + 1]); self.assertTrue((root / 'composer.lock').is_file())
                return 'built'
            if command[:3] == ['docker', 'image', 'inspect']:
                return json.dumps([{'Id': CONFIG, 'Os': 'linux', 'Architecture': 'amd64'}])
            if command[:2] == ['docker', 'run']:
                self.assertEqual(active['case']['fixture'], 'php-procfile')
                self.assertEqual(command[-1], CONFIG); launches.append(command)
                return marker()
            return ''
        def http(config, arch):
            self.assertIn(active['case']['fixture'], set(MODES) - {'php-procfile'})
            self.assertEqual((config, arch), (CONFIG, 'amd64'))
            return marker().encode()
        def scan(*args): scans.append(args[6]['fixture'])
        with tempfile.TemporaryDirectory() as temp, patch.object(matrix, 'verify_inputs', return_value={}), \
                patch.object(matrix, 'matrix', return_value=plan), patch.object(matrix, 'scan_case', side_effect=scan), \
                patch('smoke.verify_http', side_effect=http) as web:
            result = matrix.accept(manifest, 'amd64', 'scanner', 'lock', Path(temp) / 'proof', execute)
            self.assertTrue(result['complete'])
            self.assertEqual(len(list((Path(temp) / 'proof').glob('php-*/runtime.log'))), 8)
        self.assertEqual(len(set(builds)), 8)
        self.assertEqual(len(launches), 2); self.assertEqual(web.call_count, 6)
        self.assertEqual(len(scans), 8)
        self.assertEqual({row['runtime_stage'] for row in result['cases'] if row['fixture'] == 'php-procfile'}, {'launch-runtime'})

    def test_receipts_reject_old_single_mode_counts_or_omitted_mode_plan_hash(self):
        manifest = self.manifest(); plan = matrix.matrix(manifest, 'amd64')
        receipt = {'complete': True, 'cases': len(plan['cases']), 'unsupported': plan['unsupported'],
                   'manifest_identity_sha256': matrix.manifest_identity(manifest),
                   'supported_ui_choices': len({(c['language'], c['requested_version']) for c in plan['cases']}),
                   'plan_sha256': hashlib.sha256(matrix.canonical(plan)).hexdigest(),
                   'input_manifest_sha256': 'a' * 64, 'result_sha256': 'b' * 64}
        matrix.validate_receipt(manifest, 'amd64', receipt)
        for change in ('count', 'hash'):
            invalid = copy.deepcopy(receipt)
            if change == 'count': invalid['cases'] -= 6
            else:
                omitted = copy.deepcopy(plan); omitted['cases'] = [c for c in plan['cases'] if c['fixture'] != 'php-procfile']
                invalid['plan_sha256'] = hashlib.sha256(matrix.canonical(omitted)).hexdigest()
            with self.subTest(change=change), self.assertRaises(ValueError):
                matrix.validate_receipt(manifest, 'amd64', invalid)

    def test_one_failed_startup_mode_prevents_completed_native_receipt(self):
        manifest = self.manifest(); cases = [case for case in matrix.matrix(manifest, 'amd64')['cases'] if case['language'] == 'php']
        active = {}
        def execute(command):
            if command[:2] == ['pack', 'build']:
                selected = next(value.split('=', 1)[1].removesuffix('.*') for value in command if value.startswith('BP_PHP_VERSION='))
                mode = next(mode for mode in MODES if command[2].startswith('cnb-smoke-' + mode + ':'))
                active['case'] = next(case for case in cases if case['fixture'] == mode and case['requested_version'] == selected)
            if command[:3] == ['docker', 'image', 'inspect']:
                return json.dumps([{'Id': CONFIG, 'Os': 'linux', 'Architecture': 'amd64'}])
            if command[:2] == ['docker', 'run']: raise ValueError('Procfile launch failed')
            return ''
        def http(*args):
            return ('cnb-smoke-runtime:' + json.dumps({'version': active['case']['sdk_version'], 'architecture': 'amd64'})).encode()
        with tempfile.TemporaryDirectory() as temp, patch.object(matrix, 'verify_inputs', return_value={}), \
                patch.object(matrix, 'matrix', return_value={'cases': cases, 'unsupported': []}), \
                patch.object(matrix, 'scan_case'), patch('smoke.verify_http', side_effect=http):
            output = Path(temp) / 'proof'
            with self.assertRaisesRegex(ValueError, 'all-selectable runtime acceptance failed'):
                matrix.accept(manifest, 'amd64', 'scanner', 'lock', output, execute)
            result = json.loads((output / 'result.json').read_bytes())
            self.assertFalse(result['complete']); self.assertFalse(result['version_cases_complete'])
            self.assertEqual(len(result['cases']), len(cases))
            self.assertEqual({row['fixture'] for row in result['cases'] if row['status'] == 'failed'}, {'php-procfile'})


if __name__ == '__main__': unittest.main()
