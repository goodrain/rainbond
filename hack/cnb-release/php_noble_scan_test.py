"""Shared PHP images require fresh strict Noble scans, without Jammy dispositions."""
import json
import os
from pathlib import Path
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import php_smoke_scan as scan
import selectable_smoke
import smoke

SCANNER = 'docker.io/aquasec/trivy:1@sha256:' + 'a' * 64
IMAGE = 'registry.example/noble:fixed@sha256:' + 'b' * 64
CHILD = 'registry.example/noble@sha256:' + 'c' * 64
CONFIG = 'sha256:' + 'd' * 64


# capability_id: rainbond.release.php-noble-strict-scanning
class NobleScanTests(unittest.TestCase):
    def report(self):
        return {'SchemaVersion': 2, 'ArtifactType': 'container_image', 'ArtifactName': CHILD,
                'Metadata': {'ImageID': CONFIG, 'ImageConfig': {'os': 'linux', 'architecture': 'amd64'},
                             'OS': {'Family': 'ubuntu', 'Name': '24.04'}, 'RepoDigests': [CHILD]},
                'Results': [{'Target': 'Ubuntu', 'Class': 'os-pkgs', 'Type': 'ubuntu',
                             'Packages': [{'Name': 'libc6', 'Version': '2.39'}]}]}

    def execute(self, report, code=0):
        raw = json.dumps(report).encode()
        def capture(scanner, child, arch, output, **kwargs):
            self.assertEqual((scanner, child, arch), (SCANNER, CHILD, 'amd64'))
            self.assertTrue(kwargs['remote'])
            self.assertEqual(json.loads((Path(kwargs['environment']['DOCKER_CONFIG']) / 'config.json').read_text()), {'auths': {}})
            output.write_bytes(raw)
            return code, raw
        with tempfile.TemporaryDirectory() as temp, patch.object(scan, 'native_architecture', return_value='amd64'), \
                patch.object(scan.upstream, 'remote_identity', return_value=(CHILD.rsplit('@', 1)[1], CHILD, CONFIG)), \
                patch.object(scan.upstream, 'scan_raw', side_effect=capture), \
                patch.object(scan.php_header_vex, 'scan_image') as jammy:
            output = Path(temp).resolve() / 'proof'
            try:
                result = scan.scan_noble_image(SCANNER, IMAGE, 'amd64', output)
                self.assertEqual((output / 'trivy-raw.json').read_bytes(), raw)
                self.assertEqual(result['dispositions'], [])
                self.assertTrue(result['strict_clean'])
                self.assertEqual(result['config_digest'], CONFIG)
                return result
            finally:
                jammy.assert_not_called()
                self.assertFalse((output / 'auth').exists())

    def test_clean_noble_report_binds_actual_config_architecture_and_retains_raw_bytes(self):
        self.execute(self.report())

    def test_all_high_critical_findings_and_nonzero_status_block_without_dispositions(self):
        for severity in ('HIGH', 'CRITICAL'):
            report = self.report()
            report['Results'][0]['Vulnerabilities'] = [{'VulnerabilityID': 'CVE-unfixed', 'Severity': severity, 'FixedVersion': ''}]
            with self.subTest(severity=severity), self.assertRaisesRegex(ValueError, 'HIGH/CRITICAL'):
                self.execute(report, 1)
        with self.assertRaisesRegex(ValueError, 'HIGH/CRITICAL'):
            self.execute(self.report(), 1)

    def test_wrong_os_config_architecture_artifact_and_modified_findings_fail_closed(self):
        for mutate in (lambda r: r['Metadata']['OS'].update(Name='22.04'),
                       lambda r: r['Metadata'].update(ImageID='sha256:' + 'e' * 64),
                       lambda r: r['Metadata']['ImageConfig'].update(architecture='arm64'),
                       lambda r: r.update(ArtifactName='other'),
                       lambda r: r['Metadata'].update(RepoDigests=['other']),
                       lambda r: r['Results'][0].update(ModifiedFindings=[{}])):
            report = self.report(); mutate(report)
            with self.subTest(report=report), self.assertRaises(ValueError):
                self.execute(report)

    def manifest(self):
        return {'dependency_mirror': 'https://example.invalid/dependencies',
                'images': {'builder': IMAGE, 'run': IMAGE.replace('/noble:', '/run:'),
                           'php_builder': IMAGE, 'php_run': IMAGE.replace('/noble:', '/run:')},
                'image_architectures': {role: ['amd64', 'arm64'] for role in ('builder', 'run', 'php_builder', 'php_run')}}

    def test_shared_detection_requires_both_complete_exact_aliases(self):
        self.assertTrue(scan.shared_noble(self.manifest()))
        for role in ('builder', 'run', 'php_builder', 'php_run'):
            manifest = self.manifest(); manifest['images'][role] = ''
            self.assertFalse(scan.shared_noble(manifest))
        manifest = self.manifest(); manifest['images']['php_run'] += 'different'
        self.assertFalse(scan.shared_noble(manifest))
        self.assertFalse(scan.shared_noble({}))

    def test_invalid_inputs_and_nonempty_evidence_fail_before_registry_reads(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(scan, 'native_architecture', return_value='amd64'), \
                patch.object(scan.upstream, 'remote_identity') as remote:
            target = Path(temp).resolve() / 'proof'
            for scanner, image, arch in (('trivy:latest', IMAGE, 'amd64'), (SCANNER, 'mutable:tag', 'amd64'),
                                         (SCANNER, IMAGE, 'arm64'), (SCANNER, IMAGE, '386')):
                with self.subTest(arch=arch, scanner=scanner, image=image), self.assertRaises(ValueError):
                    scan.scan_noble_image(scanner, image, arch, target)
            self.assertFalse(target.exists())
            target.mkdir(); (target / 'existing').write_text('previous evidence')
            with self.assertRaisesRegex(ValueError, 'fresh and empty'):
                scan.scan_noble_image(SCANNER, IMAGE, 'amd64', target)
            self.assertEqual((target / 'existing').read_text(), 'previous evidence')
            remote.assert_not_called()

    def test_selectable_php_routes_shared_pair_to_strict_scan_and_legacy_to_jammy(self):
        for shared in (True, False):
            manifest = self.manifest()
            if not shared: manifest['images']['php_builder'] = 'legacy'
            with tempfile.TemporaryDirectory() as temp, patch.object(scan, 'scan_application', return_value={
                    'blocking': [], 'dispositions': [], 'child_digest': CHILD.rsplit('@', 1)[1], 'architecture': 'amd64'}) as app:
                selectable_smoke.scan_case(SCANNER, 'local:app', CONFIG, 'amd64', manifest, 'lock',
                                           {'language': 'php'}, Path(temp))
            self.assertEqual(app.call_args.kwargs.get('noble', False), shared)

    def test_default_php_smoke_uses_the_same_strict_route(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'manifest.json'; path.write_text(json.dumps(self.manifest()))
            with patch('sys.argv', ['smoke.py', '--manifest', str(path), '--architecture', 'amd64', '--scanner', SCANNER]), \
                    patch.object(smoke, 'select_fixtures', return_value={'php': ({'index.php': '<?php echo "cnb-smoke";'}, {})}), \
                    patch.object(smoke.subprocess, 'run', return_value=SimpleNamespace(stdout='cnb-smoke')), \
                    patch.object(smoke, 'verify_http'), patch.object(scan, 'scan_application', return_value={
                        'blocking': [], 'dispositions': [], 'child_digest': CHILD.rsplit('@', 1)[1], 'architecture': 'amd64'}) as app:
                smoke.main()
            self.assertIs(app.call_args.kwargs['noble'], True)
            self.assertEqual(json.loads(path.read_text())['smoke_architectures'], ['amd64'])

    def test_local_bridge_binds_strict_scan_to_the_original_config_and_cleans_up(self):
        for wrong_config in (False, True):
            def popen(command, **kwargs):
                kwargs['stdout'].write('serving on port 12345\n'); kwargs['stdout'].flush()
                return SimpleNamespace()
            def checked(command, **kwargs):
                if command[:2] == ['crane', 'digest']: return 'sha256:' + 'e' * 64
                if command[:2] == ['crane', 'manifest']: return json.dumps({'config': {'digest': CONFIG}})
                return ''
            with self.subTest(wrong_config=wrong_config), tempfile.TemporaryDirectory() as temp, \
                    patch.object(scan, 'native_architecture', return_value='amd64'), patch.object(scan, '_inspect', return_value=CONFIG), \
                    patch.object(scan.subprocess, 'Popen', side_effect=popen), patch.object(scan, '_ready'), \
                    patch.object(scan, 'checked', side_effect=checked), patch.object(scan, '_stop_registry'), \
                    patch.object(scan, '_remove_tag'), patch.object(scan.php_header_vex, 'scan_image') as jammy, \
                    patch.object(scan, 'scan_noble_image', return_value={'config_digest': 'wrong' if wrong_config else CONFIG, 'blocking': []}) as strict:
                output = Path(temp).resolve() / 'bridge'
                if wrong_config:
                    with self.assertRaisesRegex(ValueError, 'original local config'):
                        scan.scan_application(SCANNER, 'local:app', 'amd64', output, noble=True)
                else:
                    actual = scan.scan_application(SCANNER, 'local:app', 'amd64', output, noble=True)
                    self.assertEqual(actual['application_binding']['local_config_digest'], CONFIG)
                jammy.assert_not_called(); strict.assert_called_once()
                self.assertFalse((output / '.runtime').exists())

    def test_hosted_environment_scans_canonical_shared_pair_once_with_strict_noble_gate(self):
        workflow = (Path(__file__).resolve().parents[2] / '.github/workflows/cnb-smoke.yml').read_text()
        step = workflow.split('      - name: Scan environment images and build/run/scan the native applications\n', 1)[1]
        source = textwrap.dedent(step.split("          python3 - <<'PY'\n", 1)[1].split('\n          PY\n', 1)[0])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root / 'manifest.json').write_text(json.dumps(self.manifest()))
            (root / 'lock.json').write_text(json.dumps({'scanner': SCANNER}))
            with patch.dict(os.environ, {'RUNNER_TEMP': temp, 'ARCHITECTURE': 'amd64', 'CNB_SCAN_EVIDENCE_DIR': str(root / 'proof')}), \
                    patch.object(scan, 'scan_noble_image') as strict, patch.object(smoke, 'scan_image') as legacy:
                exec(compile(source, 'cnb-smoke.yml', 'exec'), {})
                self.assertEqual([call.args[1] for call in strict.call_args_list], [self.manifest()['images'][role] for role in ('builder', 'run')])
                legacy.assert_not_called()
            changed = self.manifest(); changed['image_architectures']['php_builder'] = ['amd64']
            (root / 'manifest.json').write_text(json.dumps(changed))
            with patch.dict(os.environ, {'RUNNER_TEMP': temp, 'ARCHITECTURE': 'amd64'}), \
                    patch.object(scan, 'scan_noble_image') as strict, self.assertRaisesRegex(SystemExit, 'architecture inventory'):
                exec(compile(source, 'cnb-smoke.yml', 'exec'), {})
            strict.assert_not_called()


if __name__ == '__main__':
    unittest.main()
