"""Guard invalid native engine inputs before any privileged operation."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import buildkit_smoke


class BuildKitSmokeTests(unittest.TestCase):
    def test_cache_acceptance_requires_the_completed_probe_run_vertex(self):
        run = 'sha256:' + 'a' * 64
        log = '\n'.join(json.dumps(item) for item in [
            {'vertexes': [{'digest': run, 'name': '[3/3] RUN ["/probe", "build"]'}]},
            {'vertexes': [{'digest': run, 'cached': True, 'completed': '2026-12-03T00:00:00Z'}]}])
        self.assertEqual(buildkit_smoke.cached_probe_run(log), run)

    def test_copy_cache_hits_or_unfinished_run_vertices_cannot_pass_cache_acceptance(self):
        copy = {'digest': 'sha256:' + 'b' * 64, 'name': '[2/3] COPY probe /probe',
                'cached': True, 'completed': '2026-12-03T00:00:00Z'}
        for run in [{'digest': 'sha256:' + 'a' * 64, 'name': '[3/3] RUN /probe build', 'completed': 'done'},
                    {'digest': 'sha256:' + 'a' * 64, 'name': '[3/3] RUN /probe build', 'cached': True}]:
            with self.subTest(run=run), self.assertRaisesRegex(ValueError, 'RUN vertex'):
                buildkit_smoke.cached_probe_run(json.dumps({'vertexes': [copy, run]}))

    def test_unpinned_candidate_cannot_start_a_privileged_container(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(buildkit_smoke.subprocess, 'run') as command:
            with self.assertRaisesRegex(ValueError, 'digest'):
                buildkit_smoke.run_engine('moby/buildkit:latest', 'amd64', [], '', Path(folder))
        command.assert_not_called()

    def test_architecture_mismatch_cannot_start_a_privileged_container(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(buildkit_smoke, 'native_architecture', return_value='amd64'), \
                patch.object(buildkit_smoke.subprocess, 'run') as command:
            with self.assertRaisesRegex(ValueError, 'native runner'):
                buildkit_smoke.run_engine('moby/buildkit@sha256:' + 'a' * 64, 'arm64', [], '', Path(folder))
        command.assert_not_called()
