"""Reusable preparation cannot restore another mode or rebuild a finalized intent."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import release_entry as entry
import release_intent as intent
from release_entry_test import MemoryAPI
from release_intent_test import fixture, prepared


# capability_id: rainbond.release.cnb-restore-intent-lock
class RestoreIntentLockTests(unittest.TestCase):
    def stored(self, mode='production', *, locked=True, finalized=False, phase=None):
        state, lock, manifest = fixture(mode)
        files = {}
        if finalized:
            state = prepared(state, lock, manifest)
            files = {'lock.json': lock, 'manifest.json': manifest}
        elif locked:
            # Restore must preserve the original serialized bytes, including whitespace.
            lock += b' \n'
            state = intent.pin_lock(state, lock)
            files = {'lock.json': lock}
        if phase:
            state['phase'] = phase
        api = MemoryAPI()
        journal = entry.Journal(api, state['repository'], state['id'])
        journal.save(state, files)
        return api, journal, state, lock

    def restore(self, api, state, output, *, mode=None, version=None, repository=None):
        environment = {'GITHUB_REPOSITORY': repository or state['repository'], 'GITHUB_RUN_ID': '999',
                       'GITHUB_SHA': 'a' * 40, 'GH_TOKEN': '$GITHUB_TOKEN'}
        arguments = ['release_entry.py', 'restore-lock', '--version', version or state['version'],
                     '--mode', mode or state['mode'], '--lock', str(output)]
        with patch.dict(os.environ, environment, clear=True), patch.object(entry, 'API', return_value=api), \
                patch('sys.argv', arguments):
            entry.main()

    def test_rejects_other_mode_before_restoring_any_lock_or_changing_journal(self):
        for original, requested in (('test', 'production'), ('production', 'test')):
            for locked in (False, True):
                api, _, state, _ = self.stored(original, locked=locked)
                before = copy.deepcopy((api.refs, api.objects))
                with self.subTest(original=original, requested=requested, locked=locked), tempfile.TemporaryDirectory() as folder:
                    output = Path(folder) / 'restored.json'
                    with self.assertRaisesRegex(ValueError, 'mode|cannot change'):
                        self.restore(api, state, output, mode=requested)
                    self.assertFalse(output.exists())
                self.assertEqual((api.refs, api.objects), before)

    def test_rejects_every_finalized_candidate_before_native_preparation_even_in_same_mode(self):
        for mode in ('test', 'production'):
            for phase in ('review', 'e2e', 'release_approvals', 'formal_handoff'):
                api, _, state, _ = self.stored(mode, finalized=True, phase=phase)
                before = copy.deepcopy((api.refs, api.objects))
                with self.subTest(mode=mode, phase=phase), tempfile.TemporaryDirectory() as folder:
                    output = Path(folder) / 'restored.json'
                    with self.assertRaisesRegex(ValueError, 'finalized|candidate'):
                        self.restore(api, state, output)
                    self.assertFalse(output.exists())
                self.assertEqual((api.refs, api.objects), before)

    def test_requested_intent_without_lock_remains_ready_for_its_first_resolution(self):
        api, journal, state, _ = self.stored(locked=False)
        before = journal.load()
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'restored.json'
            self.restore(api, state, output)
            self.assertFalse(output.exists())
        self.assertEqual(journal.load(), before)

    def test_pinned_unfinalized_intent_restores_exact_original_lock_bytes(self):
        for mode in ('test', 'production'):
            api, journal, state, lock = self.stored(mode)
            before = journal.load()
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                output = Path(folder) / 'restored.json'
                self.restore(api, state, output)
                self.assertEqual(output.read_bytes(), lock)
            self.assertEqual(journal.load(), before)

    def test_other_version_or_repository_cannot_substitute_a_different_original_journal(self):
        for change in ({'version': 'v6.13.0-release'}, {'repository': 'other/rainbond'}):
            api, _, state, _ = self.stored()
            before = copy.deepcopy((api.refs, api.objects))
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                output = Path(folder) / 'restored.json'
                with self.assertRaisesRegex(ValueError, 'missing|cannot change'):
                    self.restore(api, state, output, **change)
                self.assertFalse(output.exists())
            self.assertEqual((api.refs, api.objects), before)


if __name__ == '__main__':
    unittest.main()
