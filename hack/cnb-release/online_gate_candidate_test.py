"""Production gate capture validates schema-2 candidates against original lock bytes."""
import copy
import json
import unittest
from unittest.mock import patch

import buildkit_proof
import inventory
import online
import online_candidate_test as candidates
import online_gate as gate
import online_gate_test as gates


def candidate_gate():
    manifest, lock, lock_hash = candidates.OnlineCandidateTests().accepted()
    state, files, run, jobs, api = gates.fixture()
    files = {'manifest.json': gate.canonical(manifest), 'lock.json': gate.canonical(lock)}
    state['version'] = manifest['release']
    state['candidate']['manifest_sha256'] = gate.sha(files['manifest.json'])
    state['lock']['sha256'] = lock_hash
    return state, files, run, jobs, api


# capability_id: rainbond.release.cnb-online-candidate-gate
class OnlineCandidateGateTests(unittest.TestCase):
    def test_schema_two_dispatches_to_candidate_verifier_with_original_lock(self):
        manifest = {'online_readiness': {'schema_version': 2}}
        lock = {'original': 'lock'}
        with patch.object(online, 'verify_candidate', return_value=True) as candidate, patch.object(online, 'verify') as legacy:
            self.assertTrue(gate.accepted_online(manifest, lock, 'a' * 64))
        candidate.assert_called_once_with(manifest, inventory, buildkit_proof, lock, 'a' * 64)
        legacy.assert_not_called()

    def test_schema_two_without_original_lock_or_hash_cannot_fall_back_to_test_verification(self):
        manifest = {'online_readiness': {'schema_version': 2}}
        for lock, checksum in ((None, None), ({'lock': True}, None), (None, 'a' * 64)):
            with self.subTest(lock=lock, checksum=checksum), patch.object(online, 'verify_candidate') as candidate, \
                    patch.object(online, 'verify') as legacy:
                with self.assertRaisesRegex(ValueError, 'original.*lock'):
                    gate.accepted_online(manifest, lock, checksum)
                candidate.assert_not_called(); legacy.assert_not_called()

    def test_original_candidate_capture_passes_and_rejects_changed_lock_before_github(self):
        state, files, _, _, api = candidate_gate()
        before = copy.deepcopy((state, files))
        build, _ = gate.capture(state, files, api)
        self.assertEqual(build['lock_sha256'], gate.sha(files['lock.json']))
        self.assertEqual(build['online_manifest_sha256'], gate.sha(files['manifest.json']))
        self.assertEqual((state, files), before)
        files['lock.json'] += b' '
        with self.assertRaises(ValueError):
            gate.capture(state, files, lambda *args: self.fail('changed original lock reached GitHub'))

    def test_capture_binds_the_actual_raw_lock_and_keeps_custom_callback_one_argument(self):
        state, files, _, _, api = candidate_gate()
        with patch.object(gate, 'accepted_online', return_value=True) as accepted:
            gate.capture(state, files, api)
        accepted.assert_called_once_with(json.loads(files['manifest.json']), json.loads(files['lock.json']),
                                         gate.sha(files['lock.json']))
        calls = []
        gate.capture(state, files, api, verify=lambda manifest: calls.append(manifest) or True)
        self.assertEqual(calls, [json.loads(files['manifest.json'])])

    def test_legacy_dispatch_retains_explicit_test_only_verifier(self):
        manifest = {'online_readiness': {'schema_version': 1, 'test_only': True}}
        with patch.object(online, 'verify', return_value=True) as legacy, patch.object(online, 'verify_candidate') as candidate:
            self.assertTrue(gate.accepted_online(manifest))
        legacy.assert_called_once_with(manifest, inventory, buildkit_proof)
        candidate.assert_not_called()


if __name__ == '__main__': unittest.main()
