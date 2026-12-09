"""Typed candidate receipts retain the original uploaded file bytes and native gate."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import candidate_receipt as receipt
import continuation_contract as contract
import offline_wire
import online_candidate_test as candidates
import release


def environment():
    return {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_RUN_ID': '500', 'GITHUB_RUN_ATTEMPT': '1',
            'GITHUB_SHA': 'b' * 40, 'READY_ARTIFACT_ID': '700', 'READY_ARTIFACT_NAME': 'cnb-online-ready-500-1'}


def api_fixture(environment, *, mutate=None):
    row = {'id': int(environment['READY_ARTIFACT_ID']), 'name': environment['READY_ARTIFACT_NAME'], 'expired': False,
           'workflow_run': {'id': int(environment['GITHUB_RUN_ID']), 'head_sha': environment['GITHUB_SHA']}}
    if mutate: mutate(row)
    def api(method, path):
        if method != 'GET' or path != 'repos/' + environment['GITHUB_REPOSITORY'] + '/actions/artifacts/' + environment['READY_ARTIFACT_ID']:
            raise AssertionError('unexpected artifact request')
        return row
    return api


# capability_id: rainbond.release.cnb-candidate-receipt
class CandidateReceiptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        manifest, lock, _ = candidates.OnlineCandidateTests().accepted()
        self.manifest = self.root / 'cnb-release.json'; self.lock = self.root / 'lock.json'
        self.manifest.write_bytes(contract_bytes(manifest)); self.lock.write_bytes(candidates.canonical(lock))
        self.checksum = self.root / 'cnb-release.json.sha256'
        self.checksum.write_text(release.sha256(self.manifest) + '  cnb-release.json\n')
        self.env = environment(); self.api = api_fixture(self.env)

    def create(self):
        return receipt.build_receipt(self.manifest, self.lock, self.env, self.api)

    def test_receipt_binds_exact_original_manifest_lock_checksum_and_actual_producer(self):
        result = self.create()
        self.assertEqual(result['kind'], 'rainbond-cnb-online-candidate/v1')
        self.assertEqual(result['schema_version'], 1)
        self.assertEqual(result['version'], 'v6.13.0-release')
        self.assertEqual(result['snapshot'], json.loads(self.manifest.read_bytes())['snapshot'])
        self.assertEqual(result['producer'], {'repository': 'goodrain/rainbond', 'run_id': 500, 'attempt': 1,
                                            'source_sha': 'b' * 40,
                                            'workflow_path': '.github/workflows/prepare-cnb-release.yml'})
        for key, path in [('manifest_ref', self.manifest), ('lock_ref', self.lock), ('checksum_ref', self.checksum)]:
            reference = result[key]; self.assertTrue(contract.validate_ref(reference))
            self.assertEqual(reference, {'kind': 'github_artifact', 'repository': 'goodrain/rainbond',
                'run_id': 500, 'attempt': 1, 'artifact_id': 700, 'name': 'cnb-online-ready-500-1',
                'file': path.name, 'sha256': release.sha256(path), 'size': path.stat().st_size})

    def test_corrupt_original_bytes_or_incomplete_native_acceptance_never_reads_artifact_api(self):
        original_manifest = self.manifest.read_bytes(); original_lock = self.lock.read_bytes(); original_checksum = self.checksum.read_bytes()
        for change in ('manifest-bytes', 'lock-bytes', 'checksum', 'awaiting', 'schema', 'all-versions', 'readiness-lock'):
            self.manifest.write_bytes(original_manifest); self.lock.write_bytes(original_lock); self.checksum.write_bytes(original_checksum)
            if change == 'manifest-bytes': self.manifest.write_bytes(original_manifest + b' ')
            elif change == 'lock-bytes': self.lock.write_bytes(original_lock + b' ')
            elif change == 'checksum': self.checksum.write_text('0' * 64 + '  cnb-release.json\n')
            else:
                value = json.loads(original_manifest)
                if change == 'awaiting': value['online_readiness']['state'] = 'awaiting_native_acceptance'
                elif change == 'schema': value['online_readiness'].update(schema_version=1, test_only=True)
                elif change == 'all-versions': value['all_version_smoke'].pop('arm64')
                else: value['online_readiness']['lock_sha256'] = '0' * 64
                self.manifest.write_bytes(contract_bytes(value))
                self.checksum.write_text(release.sha256(self.manifest) + '  cnb-release.json\n')
            with self.subTest(change=change), self.assertRaises(ValueError):
                receipt.build_receipt(self.manifest, self.lock, self.env,
                                      lambda *args: self.fail('invalid originals reached artifact API'))

    def test_invalid_actual_artifact_identity_and_nonpositive_ids_cannot_emit_references(self):
        for change in ('id', 'name', 'expired', 'run', 'source', 'zero', 'negative', 'attempt', 'repository'):
            env = dict(self.env)
            if change == 'zero': env['READY_ARTIFACT_ID'] = '0'
            elif change == 'negative': env['READY_ARTIFACT_ID'] = '-1'
            elif change == 'attempt': env['GITHUB_RUN_ATTEMPT'] = '0'
            elif change == 'repository': env['GITHUB_REPOSITORY'] = '../rainbond'
            def mutate(row):
                if change == 'id': row['id'] += 1
                elif change == 'name': row['name'] = 'another-artifact'
                elif change == 'expired': row['expired'] = True
                elif change == 'run': row['workflow_run']['id'] += 1
                elif change == 'source': row['workflow_run']['head_sha'] = 'f' * 40
            api = api_fixture(env, mutate=mutate)
            with self.subTest(change=change), self.assertRaises(ValueError):
                receipt.build_receipt(self.manifest, self.lock, env, api)

    def test_linked_input_or_checksum_is_rejected_and_no_original_is_rewritten(self):
        originals = {p: p.read_bytes() for p in (self.manifest, self.lock, self.checksum)}
        link = self.root / 'linked.json'; link.symlink_to(self.manifest)
        with self.assertRaises(ValueError): receipt.build_receipt(link, self.lock, self.env, self.api)
        self.checksum.unlink(); self.checksum.symlink_to(self.root / 'original-checksum')
        (self.root / 'original-checksum').write_bytes(originals[self.checksum])
        with self.assertRaises(ValueError): self.create()
        for path, raw in originals.items(): self.assertEqual(path.read_bytes(), raw)

    def test_cli_writes_verified_receipt_and_emits_only_its_typed_ap_reference(self):
        output = self.root / 'candidate-receipt.json'
        with patch.dict(os.environ, self.env, clear=True), patch.object(receipt, 'github_api', return_value=self.api), \
                patch('sys.argv', ['candidate_receipt.py', 'create', '--manifest', str(self.manifest),
                                   '--lock', str(self.lock), '--output', str(output)]):
            receipt.main()
        self.assertEqual(json.loads(output.read_bytes()), self.create())
        env = dict(self.env, READY_ARTIFACT_ID='701', READY_ARTIFACT_NAME='cnb-online-candidate-500-1')
        stream = io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch.object(receipt, 'github_api', return_value=api_fixture(env)), \
                patch('sys.argv', ['candidate_receipt.py', 'emit-ref', '--file', str(output)]), contextlib.redirect_stdout(stream):
            receipt.main()
        reference = offline_wire.decode_ref(stream.getvalue().strip())
        self.assertTrue(contract.validate_ref(reference)); self.assertEqual(reference['artifact_id'], 701)
        self.assertEqual(reference['file'], output.name); self.assertEqual(reference['sha256'], release.sha256(output))
        self.assertEqual(reference['size'], output.stat().st_size)

    def test_emit_reference_rejects_a_receipt_from_another_producer_and_arbitrary_json(self):
        output = self.root / 'candidate-receipt.json'; value = self.create()
        for change in ('producer', 'arbitrary'):
            changed = copy.deepcopy(value)
            if change == 'producer': changed['producer']['attempt'] = 2
            else: changed = {'unverified': True}
            output.write_bytes(contract_bytes(changed))
            with self.subTest(change=change), self.assertRaises(ValueError):
                receipt.receipt_reference(output, self.env, lambda *args: self.fail('foreign receipt reached artifact API'))


def contract_bytes(value):
    return json.dumps(value, sort_keys=True, indent=2).encode() + b'\n'


if __name__ == '__main__': unittest.main()
