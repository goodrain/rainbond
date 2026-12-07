"""Normal producer v1 eligibility requires one full current native attempt."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import release_build_proof as build
import release_producer_contract as producer
from release_build_proof_test import ReleaseBuildProofTests


class ReleaseAttemptPolicyTests(unittest.TestCase):
    def test_mixed_or_stale_native_attempts_rejected_before_remote_reads_without_rewriting_history(self):
        context, chosen, _, _, _, _, env = ReleaseBuildProofTests().registry_fixture()
        for mixed in (False, True):
            rows = copy.deepcopy(chosen)
            if mixed: next(iter(rows.values()))['record']['run_attempt'] = 2
            before = copy.deepcopy(rows)
            with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, 'rerun all producer jobs'):
                    producer.stage_graph(context, rows, [], directory, Path(directory) / 'facts.json',
                        registry=lambda *a, **k: self.fail('ineligible attempt must stop before registry I/O'),
                        jobs=lambda *a, **k: self.fail('ineligible attempt must stop before API I/O'))
            self.assertEqual(rows, before)

    def test_all16_current_native_successes_preserve_original_parent_in_progress(self):
        context, chosen, registry, _, _, jobs, env = ReleaseBuildProofTests().registry_fixture()
        for value in chosen.values():
            value['record']['run_attempt'] = 2
            value['sha256'] = build.sha(build.canonical(value['record']))
        parent = dict(id=500, run_attempt=2, head_sha='a' * 40, path='.github/workflows/release.yml',
                      head_branch='main', status='in_progress', conclusion=None)
        before = copy.deepcopy(parent)
        def api(path): return {'jobs': jobs} if '/jobs?' in path else parent
        # Stop after the original native attempt and run records have been checked.
        class OriginalInputsNeeded(Exception): pass
        def read(*args): raise OriginalInputsNeeded()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env, clear=True):
            with self.assertRaises(OriginalInputsNeeded):
                producer.stage_graph(context, chosen, [], directory, Path(directory) / 'facts.json',
                    registry=lambda ctx, rows, save: build.registry_receipt(ctx, rows, registry, save),
                    jobs=lambda ctx, rows: build.native_jobs(ctx, rows, api), api=api, read=read)
        self.assertEqual(parent, before)


if __name__ == '__main__': unittest.main()
