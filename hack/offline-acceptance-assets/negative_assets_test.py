"""Negative-input producer checks, never release or runtime acceptance evidence.

The local original-artifact reader checks metadata hashes and original job
identity. Archive transport/inspection are explicit seams: no signing keys or
signature bytes are produced, and these tests do not prove platform rejection.
"""
import base64
import copy
import json
import os
import sys
import types
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import assets
from assets_integration_test import OriginalArtifacts, raw, sha, tar_bytes
import negative_assets


# capability_id: rainbond.offline.negative-acceptance-assets
class NegativeAssetInputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.reader = OriginalArtifacts()
        self.expected = {'version': 'v6.13.0-release', 'cnb_manifest_sha256': 'c' * 64,
                         'lock_sha256': 'd' * 64, 'source_commits': {'rainbond': 'a' * 40}}
        self.native = 'amd64'
        self.other = 'arm64'
        self.roles = {'rbd-api': 'rbd-api', 'rbd-worker': 'rbd-worker', 'rbd-chaos': 'rbd-chaos', 'rbd-app-ui': 'rainbond'}
        self.proof = {'images': {role: {
            'image': 'registry.internal/' + role + '@sha256:' + sha((role + '/index').encode()),
            'children': {arch: 'registry.internal/' + role + '@sha256:' + sha((role + '/' + arch).encode())
                         for arch in ('amd64', 'arm64')}} for role in ('rbd-api', 'rbd-worker', 'rbd-chaos', 'rbd-mq',
                            'rbd-init-probe', 'rainbond-operator', 'rainbond-ui', 'rainbond')}}
        self.manifest = {'schema_version': 1, 'protocol': 1, 'kind': 'platform', 'key_id': 'publisher',
                         'version': self.expected['version'], 'architectures': [self.other], 'files': {}, 'required_components': list(self.roles),
                         'components': {component: {'reference': self.proof['images'][role]['image'],
                                                     'architectures': [self.other]}
                                        for component, role in self.roles.items()}}
        # A deliberately unsigned structural TAR. inspect_package is substituted
        # below; no valid/placeholder signature is created or published.
        archive = tar_bytes({'bundle.json': raw(self.manifest)})
        self.row = self.reader.row(archive, 30)
        self.source = {'kind': 'rainbond-signed-offline-source', 'public_downloads_verified': True,
                       'release': self.expected['version'], 'online_manifest_sha256': self.expected['cnb_manifest_sha256'],
                       'lock_sha256': self.expected['lock_sha256'], 'offline_cnb_sha256': 'e' * 64,
                       'continuation_result_sha256': 'f' * 64}
        self._source(self.source)
        self.trust = {'publisher': 'unit-public-trust-reference'}
        self.archive_path = self.work / 'opposite-platform.tar'
        caller = mock.patch.dict('os.environ', {
            'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': self.reader.producer['workflow_path']})
        caller.start()
        self.addCleanup(caller.stop)

    def _refresh_receipt(self, row=None):
        row = self.row if row is None else row
        self.reader.refresh_receipt(row)
        receipt = assets.read_json(self.reader, row['archive_receipt_ref'])
        receipt['publisher_workflow_path'] = row['producer']['workflow_path']
        row['archive_receipt_ref'] = self.reader.put(receipt, 'archive.json', row['archive_ref']['artifact_id'])

    def _source(self, value):
        self.row['source_receipt_ref'] = self.reader.put(value, 'source.json', 30)
        self._refresh_receipt()

    def _receipt(self, **changes):
        value = copy.deepcopy(assets.read_json(self.reader, self.row['archive_receipt_ref']))
        value.update(changes)
        self.row['archive_receipt_ref'] = self.reader.put(value, 'archive.json', 30)

    def _verify(self, *, native=None, manifest=None, trust=None):
        return negative_assets.verify_wrong_architecture(
            self.row, native or self.native, self.work, self.reader, self.expected,
            self.proof, self.trust if trust is None else trust)

    def _inspection(self, manifest=None):
        return mock.patch('assets.inspect_package', return_value=(
            copy.deepcopy(self.manifest if manifest is None else manifest), None))

    def test_opposite_architecture_uses_original_signed_manifest_and_exact_refs(self):
        original_signed_job = assets.signed_job
        with mock.patch('assets.signed_job', wraps=original_signed_job) as signing, \
                mock.patch('assets.download_binary', return_value=self.archive_path) as download, \
                self._inspection() as inspection:
            result = self._verify()
        self.assertEqual(result['architecture'], self.other)
        self.assertEqual(len(self.proof['images']), 8)
        self.assertIn('rbd-mq', self.proof['images'])
        self.assertNotIn('rbd-mq', result['manifest']['components'])
        self.assertTrue(result['signature_verification_required'])
        self.assertTrue(result['closure_only'])
        self.assertFalse(result['platform_deployed'])
        signing.assert_called_once_with(self.row, self.reader)
        download.assert_called_once()
        self.assertEqual(download.call_args.args[0], self.row['archive_ref'])
        self.assertIs(download.call_args.args[2], self.reader)
        receipt = assets.read_json(self.reader, self.row['archive_receipt_ref'])
        inspection.assert_called_once_with(self.archive_path, 'platform', self.other,
            manifest_sha256=receipt['archive']['bundle_manifest_sha256'])

    def test_arm64_native_requires_only_amd64_assets(self):
        self.native, self.other = 'arm64', 'amd64'
        self.manifest['architectures'] = [self.other]
        for component, role in self.roles.items():
            self.manifest['components'][component]['architectures'] = [self.other]
            self.manifest['components'][component]['reference'] = self.proof['images'][role]['children'][self.other]
        self.row['archive_ref'] = self.reader.put(tar_bytes({'bundle.json': raw(self.manifest)}), 'package.tar', 30)
        self._refresh_receipt()
        with mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection() as inspection:
            result = self._verify()
        self.assertEqual(result['architecture'], 'amd64')
        self.assertEqual(inspection.call_args.args[2], 'amd64')

    def test_exact_other_architecture_child_refs_are_allowed(self):
        manifest = copy.deepcopy(self.manifest)
        for component, role in self.roles.items():
            manifest['components'][component]['reference'] = self.proof['images'][role]['children'][self.other]
        with mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection(manifest):
            self.assertIsNotNone(self._verify())

    def test_native_child_foreign_repo_suffix_and_mutable_ref_are_rejected(self):
        role = 'rbd-api'
        index = self.proof['images'][role]['image']
        wrong = [self.proof['images'][role]['children'][self.native],
                 index.replace('registry.internal/', 'registry.foreign/'),
                 'registry.foreign/prefix/' + index,
                 'registry.internal/rbd-api:latest']
        for reference in wrong:
            with self.subTest(reference=reference):
                manifest = copy.deepcopy(self.manifest)
                manifest['components']['rbd-api']['reference'] = reference
                with mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection(manifest):
                    with self.assertRaises(ValueError):
                        self._verify()

    def test_manifest_and_every_component_require_only_the_opposite_architecture(self):
        changes = []
        for architectures in ([self.native], [self.other, self.native], [], [self.other, self.other]):
            manifest = copy.deepcopy(self.manifest); manifest['architectures'] = architectures
            changes.append(manifest)
            for component in self.roles:
                manifest = copy.deepcopy(self.manifest); manifest['components'][component]['architectures'] = architectures
                changes.append(manifest)
        for manifest in changes:
            with self.subTest(manifest_architectures=manifest['architectures'],
                              component_architectures={name: row['architectures'] for name, row in manifest['components'].items()}):
                with mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection(manifest):
                    with self.assertRaises(ValueError):
                        self._verify()

    def test_exact_four_component_scope_is_required(self):
        for change in ('missing', 'extra'):
            manifest = copy.deepcopy(self.manifest)
            if change == 'missing':
                manifest['components'].pop('rbd-worker')
            else:
                manifest['components']['rbd-unrelated'] = copy.deepcopy(manifest['components']['rbd-api'])
            with self.subTest(change=change), mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection(manifest):
                with self.assertRaises(ValueError):
                    self._verify()

    def test_wrong_architecture_rejects_current_or_old_mq_with_valid_original_receipts(self):
        for source in ('candidate', 'old'):
            manifest = copy.deepcopy(self.manifest)
            reference = self.proof['images']['rbd-mq']['image'] if source == 'candidate' else 'registry.internal/rbd-mq@sha256:' + '0' * 64
            manifest['components']['rbd-mq'] = {'reference': reference, 'architectures': [self.other]}
            self.row['archive_ref'] = self.reader.put(tar_bytes({'bundle.json': raw(manifest)}), 'package.tar', 30)
            self._refresh_receipt()
            assets.signed_job(self.row, self.reader)
            with self.subTest(source=source), mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection(manifest):
                with self.assertRaises(ValueError):
                    self._verify()

    def test_wrong_architecture_requires_exact_required_component_list_without_mq(self):
        for required in (None, [], [*self.roles, 'rbd-mq'], [*self.roles, 'rbd-api'], ['rbd-api', 'rbd-worker', 'rbd-chaos', 'rbd-mq']):
            manifest = copy.deepcopy(self.manifest)
            if required is None:
                manifest.pop('required_components')
            else:
                manifest['required_components'] = required
            self.row['archive_ref'] = self.reader.put(tar_bytes({'bundle.json': raw(manifest)}), 'package.tar', 30)
            self._refresh_receipt()
            assets.signed_job(self.row, self.reader)
            with self.subTest(required=required), mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection(manifest):
                with self.assertRaises(ValueError):
                    self._verify()

    def test_source_release_cnb_lock_and_core_sha_bind_the_actual_candidate(self):
        for key in ('release', 'online_manifest_sha256', 'lock_sha256'):
            changed = copy.deepcopy(self.source)
            changed[key] = 'v6.12.0-release' if key == 'release' else '0' * 64
            self._source(changed)
            with self.subTest(field=key), mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection():
                with self.assertRaises(ValueError):
                    self._verify()
        self._source(self.source)
        self.row['producer']['source_sha'] = 'b' * 40
        self._refresh_receipt()
        with mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection():
            with self.assertRaises(ValueError):
                self._verify()

    def test_signed_receipt_kind_version_and_key_match_the_platform_manifest(self):
        cases = [('bundle_kind', 'build-environment'), ('version', 'v6.12.0-release'), ('key_id', 'another-publisher')]
        for key, value in cases:
            self._refresh_receipt()
            self._receipt(**{key: value})
            with self.subTest(field=key), mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection():
                with self.assertRaises(ValueError):
                    self._verify()

    def test_matching_old_manifest_and_receipt_versions_cannot_replace_the_current_release(self):
        self._receipt(version='v6.12.0-release')
        manifest = copy.deepcopy(self.manifest); manifest['version'] = 'v6.12.0-release'
        with mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection(manifest):
            with self.assertRaises(ValueError):
                self._verify()

    def test_unreviewed_publisher_is_rejected_and_explicit_platform_reusable_is_allowed(self):
        self._receipt(publisher_workflow_path='.github/workflows/unreviewed-publisher.yml')
        with mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection():
            with self.assertRaises(ValueError):
                self._verify()
        reusable = '.github/workflows/reviewed-platform-publisher.yml'
        self._receipt(publisher_workflow_path=reusable)
        with mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_PLATFORM_PUBLISHER_WORKFLOWS': reusable}), \
                mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection():
            result = self._verify()
        self.assertTrue(result['closure_only'])
        self.assertFalse(result['platform_deployed'])

    def test_unprotected_key_and_missing_caller_approval_are_rejected(self):
        with mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection():
            with self.assertRaises(ValueError):
                self._verify(trust={'another-publisher': 'unit-public-trust-reference'})
        with mock.patch.dict('os.environ', {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': ''}), \
                mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection():
            with self.assertRaises(ValueError):
                self._verify()

    def _configuration(self, rows):
        reference = self.reader.put({'publisher': base64.b64encode(b'unit-public-reference'.ljust(32, b'.')).decode()},
                                    'trust.json', 31)
        value = {'schema_version': 1, **copy.deepcopy(self.expected), 'public_trust_ref': reference,
                 'wrong_architecture': copy.deepcopy(rows)}
        inputs = self.work / 'inputs.json'
        inputs.write_bytes(raw(value))
        return inputs, value

    def _args(self, inputs, name):
        return types.SimpleNamespace(inputs=str(inputs), producer_ref_ap='original-current-candidate',
                                     output=str(self.work / name), architecture=self.native)

    def _candidate(self):
        module = types.SimpleNamespace(load_candidate=mock.Mock(return_value=(
            {'sha256': '1' * 64}, self.proof, self.expected)))
        return mock.patch.dict('sys.modules', {'acceptance_receipt': module})

    def test_no_row_emits_pending_without_reading_or_authorizing_signatures(self):
        inputs, value = self._configuration({})
        args = self._args(inputs, 'pending')
        with self._candidate(), mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256': ''}), \
                mock.patch('assets.download_binary') as download, mock.patch('assets.read_json') as read:
            result = negative_assets.verify(args)
        self.assertFalse(result['complete'])
        self.assertTrue(result['closure_only'])
        self.assertFalse(result['platform_deployed'])
        self.assertEqual(result['wrong_architecture']['status'], 'pending')
        self.assertEqual(result['genuine_bridge']['status'], 'pending')
        self.assertEqual(result['backup_restore']['status'], 'pending')
        self.assertEqual(result['original_inputs'], value)
        self.assertEqual(json.loads((Path(args.output) / 'negative-assets.json').read_bytes()), result)
        self.assertFalse((Path(args.output) / 'failure.json').exists())
        download.assert_not_called()
        read.assert_not_called()

    def test_only_the_requested_native_architecture_association_is_materialized(self):
        inputs, _ = self._configuration({self.other: self.row})
        with self._candidate(), mock.patch('assets.download_binary') as download:
            result = negative_assets.verify(self._args(inputs, 'different-native'), reader=self.reader)
        self.assertEqual(result['wrong_architecture']['status'], 'pending')
        self.assertFalse(result['complete'])
        download.assert_not_called()

    def test_valid_original_row_is_materialized_but_never_counts_as_executed_rejection(self):
        inputs, value = self._configuration({self.native: self.row})
        args = self._args(inputs, 'materialized')
        with self._candidate(), mock.patch.dict(os.environ, {
                'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256': value['public_trust_ref']['sha256']}), \
                mock.patch('assets.download_binary', return_value=self.archive_path), self._inspection():
            result = negative_assets.verify(args, reader=self.reader)
        self.assertFalse(result['complete'])
        self.assertTrue(result['closure_only'])
        self.assertFalse(result['platform_deployed'])
        material = result['wrong_architecture']
        self.assertEqual(material['status'], 'materialized')
        self.assertTrue(material['complete'])
        self.assertEqual(material['materialized']['archive_ref'], self.row['archive_ref'])
        self.assertEqual(material['materialized']['architecture'], self.other)
        self.assertTrue(material['materialized']['signature_verification_required'])
        for name in ('genuine_bridge', 'backup_restore'):
            self.assertEqual(result[name]['status'], 'pending')
            self.assertFalse(result[name]['complete'])
        self.assertEqual(json.loads((Path(args.output) / 'negative-assets.json').read_bytes()), result)

    def _assert_failure_only(self, args, stage):
        root = Path(args.output)
        failure = json.loads((root / 'failure.json').read_bytes())
        self.assertEqual(failure['stage'], stage)
        self.assertFalse(failure['complete'])
        self.assertTrue(failure['closure_only'])
        self.assertFalse(failure['platform_deployed'])
        self.assertFalse((root / 'negative-assets.json').exists())

    def test_trust_hash_mismatch_or_tampered_original_bytes_leave_failure_only(self):
        inputs, value = self._configuration({self.native: self.row})
        for name in ('wrong-anchor', 'tampered-original'):
            args = self._args(inputs, name)
            anchor = '0' * 64 if name == 'wrong-anchor' else value['public_trust_ref']['sha256']
            if name == 'tampered-original':
                self.reader.groups[31]['trust.json'] = b'{"publisher":"tampered"}'
            with self.subTest(case=name), self._candidate(), mock.patch.dict(os.environ, {
                    'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256': anchor}), \
                    mock.patch('assets.download_binary') as download:
                with self.assertRaises(ValueError):
                    negative_assets.verify(args, reader=self.reader)
            self._assert_failure_only(args, 'provisioned-public-trust')
            download.assert_not_called()

    def test_foreign_candidate_association_or_signer_source_is_rejected(self):
        inputs, value = self._configuration({self.native: self.row})
        value['source_commits']['rainbond'] = 'b' * 40
        inputs.write_bytes(raw(value))
        args = self._args(inputs, 'foreign-association')
        with self._candidate(), mock.patch('assets.download_binary') as download:
            with self.assertRaises(ValueError):
                negative_assets.verify(args, reader=self.reader)
        self._assert_failure_only(args, 'supplemental-association')
        download.assert_not_called()
        inputs, value = self._configuration({self.native: self.row})
        row = value['wrong_architecture'][self.native]
        row['producer']['source_sha'] = 'b' * 40
        # Update original receipt identity too: the source comparison must reject
        # an internally consistent foreign producer rather than stale test hashes.
        self._refresh_receipt(row)
        inputs.write_bytes(raw(value))
        args = self._args(inputs, 'foreign-signer')
        with self._candidate(), mock.patch.dict(os.environ, {
                'OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256': value['public_trust_ref']['sha256']}), \
                mock.patch('assets.download_binary') as download:
            with self.assertRaises(ValueError):
                negative_assets.verify(args, reader=self.reader)
        self._assert_failure_only(args, 'original-other-architecture-package')
        download.assert_not_called()

    def test_existing_output_is_not_clobbered(self):
        inputs, _ = self._configuration({})
        args = self._args(inputs, 'existing')
        output = Path(args.output); output.mkdir()
        sentinel = output / 'keep.txt'; sentinel.write_text('user-owned-state')
        with self._candidate():
            with self.assertRaises(ValueError):
                negative_assets.verify(args, reader=self.reader)
        self.assertEqual(sentinel.read_text(), 'user-owned-state')
        self.assertEqual([path.name for path in output.iterdir()], ['keep.txt'])

    def test_cli_forwards_current_candidate_native_architecture_and_inputs(self):
        argv = ['negative_assets.py', 'verify', '--producer-ref-ap', 'current-ref', '--inputs', 'inputs.json',
                '--architecture', self.native, '--output', 'new-output']
        with mock.patch.object(sys, 'argv', argv), mock.patch('negative_assets.verify') as verify:
            negative_assets.main()
        verify.assert_called_once()
        args = verify.call_args.args[0]
        self.assertEqual(args.producer_ref_ap, 'current-ref')
        self.assertEqual(args.architecture, self.native)
        self.assertEqual(args.inputs, 'inputs.json')
        self.assertEqual(args.output, 'new-output')

    def test_pending_descriptor_cannot_report_runtime_or_release_success(self):
        result = negative_assets.pending(self.expected, self.native)
        self.assertFalse(result['complete'])
        self.assertTrue(result['closure_only'])
        self.assertFalse(result['platform_deployed'])
        self.assertIn('wrong_architecture', result)
        self.assertIn('genuine_bridge', result)
        for name in ('wrong_architecture', 'genuine_bridge', 'backup_restore'):
            self.assertEqual(result[name]['status'], 'pending')
            self.assertFalse(result[name]['complete'])
            self.assertTrue(result[name]['reasons'])


if __name__ == '__main__':
    unittest.main()
