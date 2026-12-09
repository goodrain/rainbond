"""Reject stale candidate locks before any native publishing job starts."""
import copy
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import release


# capability_id: rainbond.release.cnb-candidate-lock
class CandidateLockTests(unittest.TestCase):
    def lock(self):
        lock = {'schema_version': 1, 'release': 'v6.13.0-release', 'go_version': '1.27.4',
                'policy': json.loads((release.HERE / 'policy.json').read_text()),
                'preparer_sha256': {}, 'worker_sha256': {}, 'buildpacks': {},
                'php': {'builder': 'upstream'}, 'noble_repair': {'recipe_version': 'current'}}
        lock['snapshot'] = release.snapshot_id(lock)
        return lock

    def checked(self, lock, version='v6.13.0-release'):
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            path = Path(folder) / 'lock.json'
            release.write_json(path, lock)
            stack.enter_context(patch.object(release, 'verify_preparers', return_value=True))
            stack.enter_context(patch.object(release.buildkit_proof, 'verify_sources', return_value=True))
            stack.enter_context(patch.object(release, 'resolve_noble_repair', return_value={'recipe_version': 'current'}))
            stack.enter_context(patch.object(release, 'resolve_php_repair', return_value=None))
            return release.load_candidate_lock(path, version)

    def test_accepts_exact_lock_and_rejects_other_release_or_mutated_snapshot(self):
        lock = self.lock()
        self.assertEqual(self.checked(lock), lock)
        with self.assertRaisesRegex(ValueError, 'release'):
            self.checked(lock, 'v6.14.0-release')
        lock['go_version'] = '1.27.5'
        with self.assertRaisesRegex(ValueError, 'snapshot'):
            self.checked(lock)

    def test_rejects_stale_policy_and_repair_even_with_recomputed_snapshot(self):
        for key in ('policy', 'noble_repair', 'php'):
            lock = self.lock()
            if key == 'policy': lock[key]['defaults']['dotnet'] = '8.0'
            elif key == 'php': lock[key]['repair'] = {'recipe_version': 'stale'}
            else: lock[key]['recipe_version'] = 'stale'
            lock.pop('snapshot')
            lock['snapshot'] = release.snapshot_id(lock)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'policy|repair'):
                self.checked(lock)

    def test_source_changes_are_checked_before_native_jobs(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'lock.json'
            release.write_json(path, self.lock())
            with patch.object(release, 'verify_preparers', side_effect=ValueError('preparation code changed')), \
                    self.assertRaisesRegex(ValueError, 'preparation code changed'):
                release.load_candidate_lock(path, 'v6.13.0-release')

    def test_policy_keeps_reviewed_dotnet_ten_default_and_rejects_unreviewed_fallback(self):
        policy = json.loads((release.HERE / 'policy.json').read_text())
        languages = {'dotnet': [{'version': v, 'default': False} for v in ('8.0', '9.0', '10.0')]}
        result = release.apply_defaults(languages, {'dotnet': policy['defaults']['dotnet']},
                                        eligible=policy.get('default_eligibility'))
        self.assertEqual([v['version'] for v in result['dotnet'] if v['default']], ['10.0'])
        with self.assertRaisesRegex(ValueError, 'eligible'):
            release.apply_defaults({'dotnet': [{'version': '11.0'}]}, {'dotnet': '10.0'},
                                   declared={'dotnet': {'amd64': ['11.0'], 'arm64': ['11.0']}},
                                   architectures={'dotnet': ['amd64', 'arm64']}, eligible=policy['default_eligibility'])
