import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('projection', Path(__file__).with_name('cnb_fetch_receipt.py'))
projection = importlib.util.module_from_spec(spec)
spec.loader.exec_module(projection)


def raw(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        items = [{'path': f'public/sdk-{n}.tgz', 'sha256': 'a' * 64} for n in range(2)]
        self.manifest = raw({'artifacts': items})
        self.plan = raw({'architecture': 'amd64', 'manifest_sha256': hashlib.sha256(self.manifest).hexdigest(),
                         'missing_count': 2, 'resources': [
                             *[{'disposition': 'missing', 'artifact': i} for i in items],
                             {'disposition': 'reuse', 'bytes': 11}]})
        transfer = {'schema_version': 1, 'files': [
            {'path': 'blobs/sha256/' + 'a' * 64, 'sha256': 'a' * 64, 'size': 7}]}
        self.receipt = {'complete': True, 'current_manifest_sha256': hashlib.sha256(self.manifest).hexdigest(),
                        'plan_sha256': hashlib.sha256(self.plan).hexdigest(), 'resources': [
                            {'artifact': i, 'sha256': 'a' * 64, 'bytes': 7, 'cas_path': 'blobs/sha256/' + 'a' * 64,
                             'upstream_uri': 'https://example.invalid/private-query-not-for-output'} for i in items],
                        'transfer_manifest': transfer, 'transfer_manifest_sha256': hashlib.sha256(raw(transfer)).hexdigest()}

    def test_deduplicated_CAS_and_reused_transient_are_distinct_from_total(self):
        result = projection.project(self.manifest, self.plan, self.receipt)
        self.assertEqual(result['total_resource_bytes'], 14)
        self.assertEqual(result['unique_CAS_bytes'], 7)
        self.assertEqual(result['maximum_resource_bytes'], 11)
        self.assertEqual(result['maximum_fetched_resource_bytes'], 7)
        self.assertEqual(result['maximum_transient_bytes'], 22)
        self.assertFalse(result['ready'])

    def test_URLs_and_extra_raw_fields_never_reach_projection(self):
        self.receipt['configuration'] = {'forbidden': 'private-marker'}
        result = json.dumps(projection.project(self.manifest, self.plan, self.receipt))
        for forbidden in ['example.invalid', 'private-marker', 'upstream_uri', 'configuration']:
            self.assertNotIn(forbidden, result)

    def test_conflicting_duplicate_CAS_size_is_rejected(self):
        self.receipt['resources'][1]['bytes'] = 8
        with self.assertRaises(ValueError):
            projection.project(self.manifest, self.plan, self.receipt)

    def test_wrong_manifest_and_incomplete_transfer_are_rejected(self):
        for field in ['current_manifest_sha256', 'plan_sha256', 'transfer_manifest_sha256']:
            value = copy.deepcopy(self.receipt)
            value[field] = 'b' * 64
            with self.assertRaises(ValueError):
                projection.project(self.manifest, self.plan, value)

    def test_traversal_and_control_characters_are_rejected(self):
        for path in ['../x', '/x', 'a/../b', 'a\nb', 'a?credential=x']:
            with self.assertRaises(ValueError):
                projection.public_path(path)

    def test_numeric_budget_does_not_allow_extra_fields_or_inconsistent_enum(self):
        value = {k: 0 for k in projection.BUDGET_NUMBERS}
        value.update(kind='original_reserve_budget', schema_version=1, architecture='amd64',
                     reserve_bytes=1024**3, required_free_bytes=10, required_transfer_live_bytes=10,
                     available_bytes=9, target_free_state='insufficient')
        self.assertEqual(projection.budget_projection(value)['target_free_state'], 'insufficient')
        for extra in [{'url': 'https://example.invalid'}, {'target_free_state': 'sufficient'}, {'available_bytes': True}]:
            with self.assertRaises(ValueError):
                projection.budget_projection({**value, **extra})


if __name__ == '__main__':
    unittest.main()
