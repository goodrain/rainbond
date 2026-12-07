"""Hermetic normal-prepare transitions; no repository downloads or candidate execution."""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

import console_os_metadata as metadata
import release


READY = {'status': 'current_metadata_ready', 'network_fetches': 0,
         'minimum_validity_hours': 48, 'package_pins_changed': False}
EXPIRED = {'status': 'needs_metadata_refresh', 'reason': 'metadata_expired'}
IDENTITY = {'commit': 'a' * 40, 'tree': 'b' * 40}
ROOT = Path(__file__).resolve().parents[2]


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.root = self.folder / 'console'
        for relative in (*metadata.FILES, metadata.TOOL, metadata.PREFIX + 'verify_packages.py'):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('reviewed ' + relative)
        for group in ('curl', 'mariadb'):
            lock = {'schema': 2, 'repository_url': 'https://official.example.invalid/' + group,
                    'metadata_sha256': 'c' * 64, 'inrelease_sha256': 'c' * 64,
                    'packages': {'pkg': {'version': '1', 'dependencies': ['fixed'], 'sha256': 'd' * 64}},
                    'package_sets': {'runtime': ['pkg']},
                    'indexes': {arch: {'file': group + '-' + arch, 'repository_path': 'fixed/' + arch,
                                       'size': 3, 'sha256': 'e' * 64} for arch in ('amd64', 'arm64')}}
            (self.root / (metadata.PREFIX + group + '-package-lock.json')).write_text(json.dumps(lock))
        self.before = metadata.inventory(self.root)
        self.work = self.folder / 'prepare'
        self.keyring = self.folder / 'existing-trusted-keyring.gpg'
        self.keyring.write_bytes(metadata.DEFAULT_KEYRING.read_bytes())
        identity = patch.object(metadata, 'source_identity', return_value=IDENTITY)
        identity.start()
        self.addCleanup(identity.stop)
        git = patch.object(metadata.subprocess, 'run', return_value=SimpleNamespace(stdout='', returncode=0))
        git.start()
        self.addCleanup(git.stop)

    def candidate(self, output):
        overlay = output / metadata.PREFIX
        overlay.mkdir(parents=True)
        for relative in metadata.FILES:
            path = output / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.root / relative, path)
        lock = output / (metadata.PREFIX + 'curl-package-lock.json')
        value = json.loads(lock.read_text())
        value['metadata_sha256'] = value['inrelease_sha256'] = 'f' * 64
        value['indexes']['amd64'].update(sha256='1' * 64, size=4)
        lock.write_text(json.dumps(value))
        (output / (metadata.PREFIX + 'package-locks/curl-InRelease')).write_text('renewed signed release')
        # Work files and reports must never be copied into the source PR.
        (output / '.signature-curl').mkdir()
        (output / '.signature-curl/diagnostic').write_text('signature receipt')
        report = {'status': 'review_candidate_not_approved', 'minimum_validity_hours': 48,
                  'package_pins_changed': False, 'input_files_modified': False,
                  'groups': [{'group': group, 'pins_preserved': True,
                              'package_identity_and_dependency_changes': []} for group in ('curl', 'mariadb')],
                  'changed_files': []}
        for relative in metadata.FILES:
            before = metadata.digest((self.root / relative).read_bytes())
            after = metadata.digest((output / relative).read_bytes())
            if before != after:
                report['changed_files'].append({'path': relative, 'before_sha256': before, 'after_sha256': after})
        (output / 'REFRESH_REPORT.json').write_text(json.dumps(report))

    def renewal_tool(self, root, lock_dir, keyring, *, output=None):
        self.assertEqual(keyring, self.keyring)
        if output is not None:
            self.candidate(output)
            return 0, {'status': 'review_candidate_not_approved', 'package_pins_changed': False}
        return (3, EXPIRED) if lock_dir == self.root / metadata.PREFIX else (0, READY)

    def prepare(self, side_effect):
        with patch.object(metadata, 'run_tool', side_effect=side_effect):
            return metadata.prepare(self.root, self.work, self.keyring)

    # capability_id: rainbond.release.console-signed-os-metadata-normal-prepare
    def test_current_metadata_reuses_all_source_bytes_and_performs_only_check(self):
        with patch.object(metadata, 'run_tool', return_value=(0, READY)) as tool:
            receipt = metadata.prepare(self.root, self.work, self.keyring)
        tool.assert_called_once_with(self.root, self.root / metadata.PREFIX, self.keyring)
        self.assertEqual(metadata.inventory(self.root), self.before)
        self.assertEqual(receipt['status'], 'current_metadata_ready')
        self.assertEqual(receipt['changed_files'], [])
        self.assertEqual(set(metadata.verified_hashes(self.root, receipt)), set(metadata.FILES))

    def test_expiry_routes_only_authenticated_metadata_to_same_source_pr(self):
        receipt = self.prepare(self.renewal_tool)
        self.assertEqual(receipt['status'], 'metadata_review_candidate')
        self.assertEqual(len(receipt['changed_files']), 2)
        changed = {name for name in self.before if self.before[name] != metadata.inventory(self.root)[name]}
        self.assertEqual(changed, {row['path'] for row in receipt['changed_files']})
        self.assertFalse((self.root / 'REFRESH_REPORT.json').exists())
        self.assertFalse((self.root / '.signature-curl').exists())
        self.assertEqual(set(metadata.verified_hashes(self.root, receipt)), set(metadata.FILES))

    def test_short_validity_uses_same_refresh_transition(self):
        def tool(root, lock_dir, keyring, **kwargs):
            if lock_dir == self.root / metadata.PREFIX and not kwargs.get('output'):
                return 3, dict(EXPIRED, reason='metadata_validity_too_short')
            return self.renewal_tool(root, lock_dir, keyring, **kwargs)
        self.assertEqual(self.prepare(tool)['status'], 'metadata_review_candidate')

    def test_bad_signature_or_unexpected_status_blocks_before_refresh(self):
        for code, report in [(2, {'status': 'blocked', 'reason': 'signature_failed'}),
                             (3, dict(EXPIRED, reason='signature_failed')), (0, dict(READY, network_fetches=1))]:
            with self.subTest(code=code, report=report), patch.object(metadata, 'run_tool', return_value=(code, report)) as tool:
                with self.assertRaises(ValueError):
                    metadata.prepare(self.root, self.work, self.keyring)
                tool.assert_called_once()
                self.assertEqual(metadata.inventory(self.root), self.before)
            shutil.rmtree(self.work)

    def test_failed_refresh_leaves_source_unchanged(self):
        with patch.object(metadata, 'run_tool', side_effect=[(3, EXPIRED), (2, {'status': 'blocked'})]):
            with self.assertRaisesRegex(ValueError, 'refresh blocked'):
                metadata.prepare(self.root, self.work, self.keyring)
        self.assertEqual(metadata.inventory(self.root), self.before)

    def test_dependency_role_repository_and_package_changes_are_rejected(self):
        candidate = self.folder / 'candidate'
        self.candidate(candidate)
        path = candidate / (metadata.PREFIX + 'curl-package-lock.json')
        original = json.loads(path.read_text())
        for change in ('dependency', 'role', 'repository', 'index-path', 'new-field'):
            value = copy.deepcopy(original)
            if change == 'dependency':
                value['packages']['pkg']['dependencies'] = ['new']
            elif change == 'role':
                value['package_sets']['runtime'] = []
            elif change == 'repository':
                value['repository_url'] += 'other'
            elif change == 'index-path':
                value['indexes']['amd64']['repository_path'] = 'other'
            else:
                value['new'] = True
            path.write_text(json.dumps(value))
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'policy changed'):
                metadata.validate_overlay(self.root, candidate)

    def test_unlisted_metadata_symlink_and_forged_change_report_are_rejected(self):
        candidate = self.folder / 'candidate'
        self.candidate(candidate)
        extra = candidate / (metadata.PREFIX + 'unexpected.py')
        extra.write_text('unexpected')
        with self.assertRaisesRegex(ValueError, 'exactly the eight'):
            metadata.validate_overlay(self.root, candidate)
        extra.unlink()
        path = candidate / metadata.FILES[-1]
        path.unlink()
        path.symlink_to(self.root / metadata.FILES[-1])
        with self.assertRaisesRegex(ValueError, 'linked'):
            metadata.validate_overlay(self.root, candidate)
        path.unlink()
        shutil.copyfile(self.root / metadata.FILES[-1], path)
        report = candidate / 'REFRESH_REPORT.json'
        value = json.loads(report.read_text())
        value['changed_files'] = []
        report.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'changed-file receipt'):
            metadata.validate_overlay(self.root, candidate)

    def test_candidate_recheck_failure_never_applies_overlay(self):
        def tool(root, lock_dir, keyring, **kwargs):
            if lock_dir != self.root / metadata.PREFIX:
                return 2, {'status': 'blocked'}
            return self.renewal_tool(root, lock_dir, keyring, **kwargs)
        with self.assertRaisesRegex(ValueError, 'independent current check'):
            self.prepare(tool)
        self.assertEqual(metadata.inventory(self.root), self.before)

    def test_missing_tool_or_mutated_input_never_advances_source_pr(self):
        (self.root / metadata.TOOL).unlink()
        with self.assertRaisesRegex(ValueError, 'missing or linked'):
            self.prepare(self.renewal_tool)
        (self.root / metadata.TOOL).write_text('restored')
        def mutating_tool(*args, **kwargs):
            (self.root / metadata.FILES[0]).write_text('unexpected input mutation')
            return 0, READY
        with self.assertRaisesRegex(ValueError, 'modified its inputs'):
            self.prepare(mutating_tool)

    def test_receipt_binds_checkout_identity_and_all_os_source_bytes(self):
        receipt = self.prepare(lambda *a, **k: (0, READY))
        with patch.object(metadata, 'source_identity', return_value=dict(IDENTITY, commit='c' * 40)):
            with self.assertRaisesRegex(ValueError, 'source identity changed'):
                metadata.verified_hashes(self.root, receipt)
        (self.root / metadata.TOOL).write_text('tool changed after check')
        with self.assertRaisesRegex(ValueError, 'bytes changed'):
            metadata.verified_hashes(self.root, receipt)

    def test_readonly_native_guard_has_no_refresh_transition_or_source_mutation(self):
        with patch.object(metadata, 'run_tool', return_value=(0, READY)) as tool:
            report = metadata.check_current(self.root, self.keyring)
        tool.assert_called_once_with(self.root, self.root / metadata.PREFIX, self.keyring)
        self.assertEqual(report['debian_keyring']['sha256'], metadata.KEYRING_SHA256)
        with patch.object(metadata, 'run_tool', return_value=(3, EXPIRED)) as tool:
            with self.assertRaisesRegex(ValueError, 'merged Console signed metadata check blocked'):
                metadata.check_current(self.root, self.keyring)
        tool.assert_called_once()
        self.assertEqual(metadata.inventory(self.root), self.before)

    def test_stock_old_keyring_is_rejected_before_check_or_refresh_and_receipt_binding(self):
        old_keyring = metadata.TRUST_DIR / 'testdata/noble-2023.4ubuntu1-debian-archive-keyring.gpg'
        with patch.object(metadata, 'run_tool') as tool:
            with self.assertRaisesRegex(ValueError, 'keyring differs'):
                metadata.prepare(self.root, self.work, old_keyring)
            with self.assertRaisesRegex(ValueError, 'keyring differs'):
                metadata.check_current(self.root, old_keyring)
        tool.assert_not_called()
        self.assertFalse(self.work.exists())
        receipt = self.prepare(lambda *a, **k: (0, READY))
        receipt['debian_keyring']['sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'keyring binding changed'):
            metadata.verified_hashes(self.root, receipt)

    def test_finalize_binds_metadata_hashes_into_existing_console_generated_files(self):
        receipt = self.prepare(lambda *a, **k: (0, READY))
        receipt_path = self.folder / 'receipt.json'
        receipt_path.write_text(json.dumps(receipt))
        source = self.root / 'console/utils/cnb_build.py'
        source.parent.mkdir(parents=True)
        source.write_text('DEFAULT_CNB_BUILDER_IMAGE = "old"\nDEFAULT_PHP_CNB_BUILDER_IMAGE = "old"\n')
        manifest = self.folder / 'manifest.json'
        manifest.write_text(json.dumps({'images': {'builder': 'fixed-builder', 'php_builder': 'fixed-php'}}))
        args = SimpleNamespace(manifest=manifest, repo=self.folder, console=self.root, console_os_metadata=receipt_path)
        with patch('platform_sync.apply_manifest'), patch('platform_sync.generate_files', return_value={}):
            release.finalize(args)
        generated = json.loads(manifest.read_text())['console_generated_files']
        self.assertEqual(set(generated), set(metadata.FILES) | {'console/utils/cnb_build.py'})
        self.assertTrue(all(generated[name] == value for name, value in receipt['metadata_files'].items()))
        old_manifest = manifest.read_bytes()
        old_source = source.read_bytes()
        (self.root / metadata.FILES[-1]).write_text('tampered after check')
        with self.assertRaisesRegex(ValueError, 'bytes changed'):
            release.finalize(args)
        self.assertEqual(manifest.read_bytes(), old_manifest)
        self.assertEqual(source.read_bytes(), old_source)

    def test_child_process_has_fixed_groups_margin_and_no_release_credentials(self):
        with patch.dict(os.environ, {'E2E_READ_TOKEN': 'test-only-placeholder', 'GH_TOKEN': 'test-only-placeholder',
                                     'HTTPS_PROXY': 'https://not-used.invalid'}), \
                patch.object(metadata.subprocess, 'run', return_value=SimpleNamespace(stdout=json.dumps(READY), returncode=0)) as run:
            self.assertEqual(metadata.run_tool(self.root, self.root / metadata.PREFIX, self.keyring), (0, READY))
        command = run.call_args.args[0]
        self.assertEqual(command[-5:], ['48', '--groups', 'curl', 'mariadb', '--check-current'])
        self.assertIn('--minimum-validity-hours', command)
        self.assertTrue(command[-1] == '--check-current')
        self.assertFalse(set(run.call_args.kwargs['env']) & {'E2E_READ_TOKEN', 'GH_TOKEN', 'CROSS_REPO_RELEASE_TOKEN', 'HTTPS_PROXY'})
        self.assertEqual(run.call_args.kwargs['env']['PYTHONDONTWRITEBYTECODE'], '1')


class WorkflowTests(unittest.TestCase):
    def workflow(self, name):
        return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())

    def test_normal_prepare_orders_check_before_finalize_and_pr_with_exact_allowlist(self):
        steps = self.workflow('prepare-cnb-release.yml')['jobs']['finalize']['steps']
        generate = next(step['run'] for step in steps if 'release.py finalize' in step.get('run', ''))
        self.assertLess(generate.index('console_os_metadata.py'), generate.index('release.py finalize'))
        self.assertIn('--console-os-metadata "$RUNNER_TEMP/console-os-metadata-receipt.json"', generate)
        self.assertIn('--debian-keyring hack/cnb-release/os-metadata-trust/debian-archive-keyring.gpg', generate)
        pr = next(step for step in steps if step.get('id') == 'console-pr')
        self.assertEqual(set(pr['with']['add-paths'].splitlines()), set(metadata.FILES) | {'console/utils/cnb_build.py'})
        self.assertIn('console_os_metadata.py', release.PREPARER_FILES)

    def test_native_producer_rechecks_fixed_merged_source_and_cannot_refresh(self):
        steps = self.workflow('release-v6.yml')['jobs']['rainbond-allinone']['steps']
        check = next(i for i, step in enumerate(steps) if 'console_os_metadata.py' in step.get('run', ''))
        build = next(i for i, step in enumerate(steps) if step.get('id') == 'build')
        self.assertLess(check, build)
        self.assertEqual(steps[check]['working-directory'], 'source')
        self.assertEqual(steps[check]['if'], "inputs.producer_context != ''")
        self.assertIn('--console . --check-current --debian-keyring', steps[check]['run'])
        self.assertIn('$GITHUB_WORKSPACE/.release-control/hack/cnb-release/os-metadata-trust/debian-archive-keyring.gpg', steps[check]['run'])
        self.assertNotIn('--output', steps[check]['run'])
        for name in ('prepare-cnb-release.yml', 'release-v6.yml'):
            jobs = self.workflow(name)['jobs']
            job = jobs['finalize'] if name == 'prepare-cnb-release.yml' else jobs['rainbond-allinone']
            for step in job['steps']:
                if 'apt-get install' in step.get('run', ''):
                    self.assertNotIn('debian-archive-keyring', step['run'])


class KeyringSignatureTests(unittest.TestCase):
    def setUp(self):
        self.provenance = json.loads((metadata.TRUST_DIR / 'provenance.json').read_text())
        self.fixture = metadata.TRUST_DIR / self.provenance['real_signature_test']['inrelease_file']
        self.assertEqual(metadata.digest(self.fixture.read_bytes()),
                         self.provenance['real_signature_test']['inrelease_sha256'])

    def verify(self, keyring):
        with tempfile.TemporaryDirectory() as home:
            os.chmod(home, 0o700)
            return subprocess.run(['gpgv', '--homedir', home, '--status-fd', '1', '--keyring', str(keyring),
                                   str(self.fixture)], capture_output=True, text=True,
                                  env={'PATH': os.environ['PATH'], 'LC_ALL': 'C'})

    def test_real_signature_accepts_only_reviewed_keyring_with_both_debian_signers(self):
        identity = metadata.trusted_keyring(metadata.DEFAULT_KEYRING)
        self.assertEqual(identity['sha256'], self.provenance['keyring_sha256'])
        result = self.verify(metadata.DEFAULT_KEYRING)
        self.assertEqual(result.returncode, 0, 'reviewed Debian keyring failed real gpgv verification')
        fingerprints = {line.split()[-1] for line in result.stdout.splitlines()
                        if line.startswith('[GNUPG:] VALIDSIG ')}
        self.assertEqual(fingerprints, set(self.provenance['expected_release_primary_fingerprints']))
        for tag in ('NO_PUBKEY', 'BADSIG', 'ERRSIG', 'EXPSIG', 'EXPKEYSIG', 'REVKEYSIG'):
            self.assertNotIn('[GNUPG:] ' + tag, result.stdout)

    def test_real_stock_noble_keyring_cannot_pass_on_one_good_signature(self):
        fixture = self.provenance['real_signature_test']
        old = metadata.TRUST_DIR / fixture['old_keyring_file']
        self.assertEqual(metadata.digest(old.read_bytes()), fixture['old_keyring_sha256'])
        result = self.verify(old)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('[GNUPG:] GOODSIG ', result.stdout, 'negative fixture must demonstrate a partially valid signature')
        self.assertIn('[GNUPG:] NO_PUBKEY 78DBA3BC47EF2265', result.stdout)
        with self.assertRaisesRegex(ValueError, 'keyring differs'):
            metadata.trusted_keyring(old)

    def test_keyring_tamper_or_link_never_uses_another_trust_source(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'keyring'
            path.write_bytes(metadata.DEFAULT_KEYRING.read_bytes() + b'tampered')
            with self.assertRaisesRegex(ValueError, 'keyring differs'):
                metadata.trusted_keyring(path)
            path.unlink()
            path.symlink_to(metadata.DEFAULT_KEYRING)
            with self.assertRaisesRegex(ValueError, 'missing or linked'):
                metadata.trusted_keyring(path)


if __name__ == '__main__':
    unittest.main()
