import copy
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import scenario_composition as composition


class ScenarioCompositionTests(unittest.TestCase):
    def inputs(self):
        expected = {'version': 'v6.13.0-release', 'source_commits': {'rainbond': 'a'*40},
                    'candidate_producer': {'run_id': 7}, 'producer_file_sha256': 'b'*64,
                    'cnb_manifest_sha256': 'c'*64, 'lock_sha256': 'd'*64,
                    'entrypoints_sha256': 'e'*64, 'registry_refs': []}
        producer = {'repository': 'goodrain/rainbond', 'run_id': 8, 'attempt': 1,
                    'source_sha': 'a'*40, 'workflow_path': '.github/workflows/release-613-acceptance.yml'}
        base = {**copy.deepcopy(expected), 'schema_version': 1, 'producer': producer, 'architecture': 'arm64', 'scenario_ready': True,
                'child_exit_code': 0, 'platform_deployed': True, 'test_only': False}
        current = {**copy.deepcopy(base), 'kind': 'rainbond-disconnected-runtime-evidence', 'scenario': 'current-candidate', 'container_id': 'current',
                   'cluster_uid': 'current-cluster', 'rbd_system_uid': 'current-rbd',
                   'online_negative_cases_passed': True, 'online_negative_required_cases': {
                       'counterfactual_target_not_completed': True, 'rejected_upgrade_preserves_state': True},
                   **{name: True for name in composition.CURRENT_CHECKS}}
        legacy = {**copy.deepcopy(base), 'kind': 'rainbond-controlled612-first-migration', 'scenario': 'controlled-official612', 'container_id': 'legacy',
                  'cluster_uid': 'legacy-cluster', 'rbd_system_uid': 'legacy-rbd',
                  **{name: True for name in composition.LEGACY_CHECKS},
                  'legacy_claims': {'unknown_queues_observed': False, 'legacy_mq_empty_claimed': False,
                                    'old_messages_new_freeze_claimed': False}}
        return current, legacy, expected, producer

    def test_both_complete_independent_instances_are_required(self):
        current, legacy, expected, producer = self.inputs()
        result = composition.compose(current, legacy, expected, 'arm64', producer)
        self.assertTrue(result['ready'])
        self.assertTrue(all(result[name] is True for name in composition.CHECKS))
        for key in ('container_id', 'cluster_uid', 'rbd_system_uid'):
            altered = copy.deepcopy(legacy); altered[key] = current[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                composition.compose(current, altered, expected, 'arm64', producer)

    def test_no_missing_or_failed_check_can_be_filled_by_the_other_scope(self):
        for scope, names in (('current', composition.CURRENT_CHECKS), ('legacy', composition.LEGACY_CHECKS)):
            for name in names:
                current, legacy, expected, producer = self.inputs()
                (current if scope == 'current' else legacy)[name] = False
                with self.subTest(scope=scope, name=name), self.assertRaises(ValueError):
                    composition.compose(current, legacy, expected, 'arm64', producer)

    def test_offline_negative_success_alone_cannot_authorize_missing_native_api_cases(self):
        current, legacy, expected, producer = self.inputs()
        current.pop('online_negative_required_cases')
        with self.assertRaises(ValueError): composition.compose(current, legacy, expected, 'arm64', producer)

    def test_failed_execution_binding_drift_and_unearned_legacy_claims_are_rejected(self):
        for key, value in [('child_exit_code', 1), ('scenario_ready', False), ('platform_deployed', False),
                           ('test_only', True), ('entrypoints_sha256', 'f'*64), ('architecture', 'amd64')]:
            current, legacy, expected, producer = self.inputs(); legacy[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                composition.compose(current, legacy, expected, 'arm64', producer)
        current, legacy, expected, producer = self.inputs()
        legacy['legacy_claims']['old_messages_new_freeze_claimed'] = True
        with self.assertRaises(ValueError): composition.compose(current, legacy, expected, 'arm64', producer)

    def test_public_evidence_keeps_exact_original_scope_bytes_and_only_one_formal_runtime(self):
        current, legacy, expected, producer = self.inputs()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            originals = {}
            for value in (current, legacy):
                directory = root / 'scenarios' / value['scenario']; directory.mkdir(parents=True)
                raw = (json.dumps({**value, 'padding': 'x' * (3 * 1024**2)}) + '\n').encode()
                path = directory / ('runtime-result.json' if value is current else 'legacy-journey-result.json'); path.write_bytes(raw)
                value['padding'] = 'x' * (3 * 1024**2)
                originals[value['scenario']] = raw
                value['evidence_paths'] = [str(path)]
            result = composition.write_combined(current, legacy, expected, 'arm64', producer, root/'evidence')
            self.assertLessEqual(len(result['evidence_paths']), 63)
            documents = [json.loads(Path(path).read_bytes()) for path in result['evidence_paths']]
            self.assertEqual(sum(item['kind'] == 'rainbond-disconnected-runtime-evidence' for item in documents), 1)
            reconstructed = {}
            for document in documents:
                self.assertLessEqual(len(json.dumps(document).encode()), 4 * 1024**2)
                for row in document.get('records', []):
                    raw = base64.b64decode(row['raw_base64'], validate=True)
                    self.assertEqual(hashlib.sha256(raw).hexdigest(), row['fragment_sha256'])
                    reconstructed.setdefault(row['scenario'], []).append((row['part_index'], raw, row))
            for name, fragments in reconstructed.items():
                raw = b''.join(row[1] for row in sorted(fragments))
                self.assertEqual(raw, originals[name])
                self.assertEqual(hashlib.sha256(raw).hexdigest(), fragments[0][2]['sha256'])

    def test_linked_or_outside_originals_and_existing_outputs_cannot_be_published(self):
        current, legacy, expected, producer = self.inputs()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for value in (current, legacy):
                directory = root/'scenarios'/value['scenario']; directory.mkdir(parents=True)
                path = directory/'proof.json'; path.write_text('{}')
                value['evidence_paths'] = [str(path)]
            path = Path(current['evidence_paths'][0]); path.unlink(); path.symlink_to(Path(legacy['evidence_paths'][0]))
            with self.assertRaises(ValueError):
                composition.write_combined(current, legacy, expected, 'arm64', producer, root/'evidence')
            path.unlink(); path.write_text('{}')
            (root/'evidence').mkdir(exist_ok=True)
            with self.assertRaises(ValueError):
                composition.write_combined(current, legacy, expected, 'arm64', producer, root/'evidence')

    def test_green_execution_header_cannot_cover_a_failed_or_fixture_original(self):
        for changed in ({'scenario_ready': False}, {'network_isolated': False}, {'platform_deployed': False},
                        {'test_only': True}, {'diagnostic': {'fixture_only': True}},
                        {'producer': {'run_id': 999}}, {'container_id': 'other'}):
            current, legacy, expected, producer = self.inputs()
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                for value in (current, legacy):
                    directory = root/'scenarios'/value['scenario']; directory.mkdir(parents=True)
                    name = 'runtime-result.json' if value is current else 'legacy-journey-result.json'
                    path = directory/name
                    path.write_text(json.dumps({**value, **(changed if value is current else {})}))
                    value['evidence_paths'] = [str(path)]
                with self.assertRaises(ValueError):
                    composition.write_combined(current, legacy, expected, 'arm64', producer, root/'evidence')

    def test_original_current_result_must_itself_contain_the_required_online_observations(self):
        current, legacy, expected, producer = self.inputs()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for value in (current, legacy):
                directory = root/'scenarios'/value['scenario']; directory.mkdir(parents=True)
                raw = copy.deepcopy(value)
                if value is current:
                    raw.pop('online_negative_cases_passed'); raw.pop('online_negative_required_cases')
                path = directory/('runtime-result.json' if value is current else 'legacy-journey-result.json')
                path.write_text(json.dumps(raw)); value['evidence_paths'] = [str(path)]
            with self.assertRaises(ValueError):
                composition.write_combined(current, legacy, expected, 'arm64', producer, root/'evidence')


if __name__ == '__main__':
    unittest.main()
