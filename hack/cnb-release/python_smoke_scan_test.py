"""Normal release source/SDK binding and strict Python smoke wiring regressions."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import python_smoke_scan as smoke

SCANNER = 'docker.io/aquasec/trivy:fixed@sha256:' + 'a' * 64
CONFIG = 'sha256:' + 'b' * 64
IMAGE = 'cnb-smoke-python:amd64'


def normal_inputs(root):
    normal, acceptance = smoke.load_contract()
    recipe = smoke.noble_repair.load_recipe()
    lock = {'release': 'v1.2.3-release', 'sources': {'rainbond': 'a' * 40}, 'scanner': SCANNER,
            'preparer_sha256': {}, 'buildpacks': {r['role'].removeprefix('buildpack-'): {'image': r['image']} for r in recipe['roles']}}
    lock['noble_repair'] = smoke.release.resolve_noble_repair(lock['buildpacks'])
    lock['snapshot'] = smoke.release.snapshot_id(lock)
    path = root / 'lock.json'; path.write_bytes(smoke.canonical(lock) + b'\n')
    manifest = {'release': lock['release'], 'sources': lock['sources'], 'snapshot': lock['snapshot'],
                'lock_sha256': smoke.sha(path.read_bytes()), 'noble_repair': {'actual-record-validated-by-release-helper': True},
                'images': {'builder': 'docker.io/rainbond/builder:future@sha256:' + 'c' * 64, 'run': 'docker.io/rainbond/run:future@sha256:' + 'd' * 64},
                'languages': {'python': [{'version': '3.14', 'default': True}]}, 'artifacts': [copy.deepcopy(normal['sdks']['amd64'])]}
    return normal, acceptance, lock, manifest, path


class NormalPythonSourceContractTests(unittest.TestCase):
    def verify(self, root, change=None):
        normal, acceptance, lock, manifest, path = normal_inputs(root)
        if change: change(lock, manifest, path)
        with patch.object(smoke.platform, 'system', return_value='Linux'), patch.object(smoke.platform, 'machine', return_value='x86_64'), patch.object(smoke.release, 'verify_preparers') as preparers, patch.object(smoke.release, 'verify_noble_repair') as native:
            result = smoke.verify_source_contract(SCANNER, IMAGE, 'amd64', manifest, path)
            preparers.assert_called_once_with(lock['preparer_sha256'])
            native.assert_called_once()
            self.assertEqual(native.call_args.args, (lock, manifest))
            return result

    def test_future_normal_snapshot_uses_real_normal_lock_recipe_and_native_proof_verifiers(self):
        with tempfile.TemporaryDirectory() as directory:
            normal, acceptance, result = self.verify(Path(directory))
            self.assertEqual(result['runtime_source_contract_sha256'], normal['runtime_source_contract_sha256'])
            self.assertEqual(acceptance['profiles']['amd64']['sha256'], '0e8b4b1f8d30fdb970029721515a7e61e5a10b164dcab2a92f1a21f42b1d6516')
            self.assertEqual(result['sdk']['sha256'], '020a93e468b48e658d38dc6d9d140605602607a635028182156a0c3b2cfc2814')

    def test_unknown_snapshot_source_scanner_sdk_uri_checksum_arch_or_python_default_is_rejected(self):
        for mode in ('snapshot', 'release', 'source', 'lock-bytes', 'scanner', 'sdk-sha', 'sdk-uri', 'sdk-arch', 'sdk-missing', 'sdk-duplicate', 'default', 'builder'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                def change(lock, manifest, path):
                    if mode == 'snapshot': manifest['snapshot'] = '0' * 16
                    elif mode == 'release': manifest['release'] = 'v9.9.9-release'
                    elif mode == 'source': manifest['sources'] = {'rainbond': '0' * 40}
                    elif mode == 'lock-bytes': path.write_bytes(path.read_bytes() + b'\n')
                    elif mode == 'scanner': lock['scanner'] = 'unlocked'; path.write_bytes(smoke.canonical(lock))
                    elif mode == 'sdk-sha': manifest['artifacts'][0]['sha256'] = '0' * 64
                    elif mode == 'sdk-uri': manifest['artifacts'][0]['uri'] = 'https://unreviewed.invalid/python.tgz'
                    elif mode == 'sdk-arch': manifest['artifacts'][0]['architectures'] = ['arm64']
                    elif mode == 'sdk-missing': manifest['artifacts'] = []
                    elif mode == 'sdk-duplicate': manifest['artifacts'] *= 2
                    elif mode == 'default': manifest['languages']['python'][0]['version'] = '3.15'
                    else: manifest['images']['builder'] = 'mutable:latest'
                with self.assertRaises(ValueError): self.verify(Path(directory), change)

    def test_missing_or_changed_native_source_proof_and_preparer_source_do_not_reach_scanner(self):
        for stage in ('preparers', 'native-proof'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                normal, acceptance, lock, manifest, path = normal_inputs(Path(directory))
                with patch.object(smoke.platform, 'system', return_value='Linux'), patch.object(smoke.platform, 'machine', return_value='x86_64'), patch.object(smoke.release, 'verify_preparers', side_effect=ValueError('changed preparer') if stage == 'preparers' else None), patch.object(smoke.release, 'verify_noble_repair', side_effect=ValueError('changed native proof')), patch.object(smoke.subprocess, 'run') as external:
                    with self.assertRaises(ValueError): smoke.verify_source_contract(SCANNER, IMAGE, 'amd64', manifest, path)
                    external.assert_not_called()


class NormalPythonApplicationGateTests(unittest.TestCase):
    def execute(self, root, *, blocked=False, failure=None):
        normal, acceptance = smoke.load_contract()
        raw = json.dumps({'SchemaVersion': 2, 'ArtifactType': 'container_image', 'Metadata': {'ImageID': CONFIG, 'ImageConfig': {'os': 'linux', 'architecture': 'amd64'}}, 'Results': [{'Class': 'lang-pkgs', 'Type': 'python-pkg', 'Vulnerabilities': [{'VulnerabilityID': 'CVE-2025-47273', 'Severity': 'HIGH'}]}]}, indent=2).encode() + b'\n'
        physical = {'config_digest': CONFIG, 'qualified': True}
        classified = {'blocking': [{'finding': {'Severity': 'CRITICAL', 'VulnerabilityID': 'CVE-NEW'}}] if blocked else [], 'dispositions': [{'status': 'not_affected'}], 'vex': {'statements': []}, 'applicability': {'config_digest': CONFIG}, 'applicability_sha256': 'e' * 64}
        runtime = {'config_digest': CONFIG, 'architecture': 'amd64', 'runtime_checks': {name: True for name in smoke.runtime_acceptance.CHECKS}}
        if failure == 'runtime': runtime['runtime_checks']['offline_venv'] = False
        wheel = b'representative download fixture; real official wheel verified in frozen native Go checks'
        class Response(io.BytesIO):
            def geturl(self): return smoke.cpython_runtime.WHEEL_URI
        order = []
        def collect(*args, **kwargs):
            order.append('physical')
            self.assertTrue(kwargs['controlled_fixture'])
            self.assertEqual(Path(args[4]).read_bytes(), raw)
            return physical
        def classify(*args):
            order.append('classify')
            self.assertEqual(args[1], physical)
            self.assertEqual(Path(args[0]).read_bytes(), raw)
            if failure in ('profile', 'extra-old-copy'): raise ValueError(failure)
            return classified
        def accept(*args): order.append('runtime'); return runtime
        output = root / 'evidence'
        with patch.object(smoke, 'verify_source_contract', return_value=(normal, acceptance, {'future_normal_source': True})), patch.object(smoke.cpython_runtime, 'WHEEL_BYTES', len(wheel)), patch.object(smoke.cpython_runtime, 'WHEEL_SHA256', smoke.sha(wheel)), patch.object(smoke.urllib.request, 'urlopen', return_value=Response(wheel)), patch.object(smoke, 'checked', return_value=json.dumps([{'Id': CONFIG, 'Os': 'linux', 'Architecture': 'amd64'}])), patch.object(smoke.subprocess, 'run', return_value=SimpleNamespace(returncode=1 if failure == 'scanner' else 0, stdout=raw)) as scanner, patch.object(smoke.evidence, 'collect', side_effect=collect), patch.object(smoke.controlled_applicability, 'classify', side_effect=classify), patch.object(smoke.runtime_acceptance, 'run', side_effect=accept) as execute:
            if blocked or failure:
                with self.assertRaises(ValueError): smoke.scan_application(SCANNER, IMAGE, 'amd64', {}, root / 'lock', output)
            else:
                result = smoke.scan_application(SCANNER, IMAGE, 'amd64', {}, root / 'lock', output)
                self.assertEqual(result['runtime']['runtime_checks'], runtime['runtime_checks'])
                self.assertEqual(result['blocking_count'], 0)
            if blocked or failure in ('profile', 'extra-old-copy', 'scanner'): execute.assert_not_called()
            if failure != 'scanner': self.assertEqual((output / 'trivy-raw.json').read_bytes(), raw)
            command = scanner.call_args.args[0]
            self.assertEqual(command[-1], CONFIG)
            self.assertNotIn('--ignore-unfixed', command)
            self.assertNotIn('--severity', command)
            self.assertEqual(command[command.index('--ignorefile') + 1], '/dev/null')
            if failure is None and not blocked: self.assertEqual(order, ['physical', 'classify', 'runtime'])
        self.assertEqual((output / 'python-runtime-acceptance.json').exists(), not (blocked or failure))

    def test_actual_fixed_config_scanner_physical_profile_then_seven_runtime_checks_are_ordered(self):
        with tempfile.TemporaryDirectory() as directory: self.execute(Path(directory))

    def test_remaining_high_critical_profile_oldcopy_scanner_or_runtime_failure_cannot_accept(self):
        with tempfile.TemporaryDirectory() as directory: self.execute(Path(directory), blocked=True)
        for failure in ('profile', 'extra-old-copy', 'scanner', 'runtime'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory: self.execute(Path(directory), failure=failure)


if __name__ == '__main__': unittest.main()
