"""Boundary and truthful-receipt checks; these never start a database."""
import copy
import json
import os
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import patch

import mysql_runner as runner


class MysqlEvidenceTests(unittest.TestCase):
    def test_remote_docker_endpoints_are_rejected_and_local_endpoint_is_pinned(self):
        for endpoint in ('ssh://customer', 'tcp://192.0.2.10:2375', 'https://example.invalid:2376'):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                runner.pin_local_docker({'DOCKER_HOST': endpoint})
        for endpoint in ('unix:///tmp/acceptance.sock', 'tcp://127.0.0.1:2375'):
            self.assertEqual(runner.pin_local_docker({'DOCKER_HOST': endpoint}), endpoint)
        try:
            runner.pin_local_docker({'DOCKER_HOST': 'unix:///tmp/acceptance.sock'})
            with patch.dict(os.environ, {'DOCKER_CONTEXT': 'changed-remote-context', 'DOCKER_HOST': 'ssh://customer'}), patch.object(runner.subprocess, 'run') as run:
                run.return_value.returncode = 0
                run.return_value.stdout = '{}'
                runner.command(['docker', 'info'])
                self.assertEqual(run.call_args.args[0][:3], ['docker', '--host', 'unix:///tmp/acceptance.sock'])
                self.assertNotIn('DOCKER_CONTEXT', run.call_args.kwargs['env'])
                self.assertNotIn('DOCKER_HOST', run.call_args.kwargs['env'])
        finally:
            runner.DOCKER_ENDPOINT = None

    def test_git_replace_cannot_change_archived_commit_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            repo = root / 'repo'
            repo.mkdir()
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
            def git(*args):
                return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(repo), *args],
                                      check=True, capture_output=True, text=True, env=env).stdout.strip()
            git('init')
            git('config', 'user.name', 'acceptance-fixture')
            git('config', 'user.email', 'fixture@example.invalid')
            (repo / 'observed.txt').write_text('original')
            git('add', 'observed.txt')
            git('commit', '-m', 'test: original fixture')
            original = git('rev-parse', 'HEAD')
            (repo / 'observed.txt').write_text('replacement')
            git('commit', '-am', 'test: replacement fixture')
            git('replace', original, git('rev-parse', 'HEAD'))
            checkout = runner.archive_source(repo, original, root, 'archived')
            self.assertEqual((checkout / 'observed.txt').read_text(), 'original')

    # capability_id: rainbond.upgrade.mysql-evidence-boundaries
    def test_requires_full_digest_empty_output_and_clean_full_commit(self):
        for image in ('mysql:8', 'sha256:7dcddc01f13b', 'mysql@sha256:' + 'a' * 63):
            with self.subTest(image=image), self.assertRaises(ValueError):
                runner.validate_image_reference(image)
        for image in ('sha256:' + 'a' * 64, 'mysql@sha256:' + 'a' * 64):
            self.assertEqual(runner.validate_image_reference(image), image)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'evidence'
            runner.prepare_output(output)
            (output / 'existing.json').write_text('{}')
            with self.assertRaises(ValueError):
                runner.prepare_output(output)
        for head, dirty in [('1234567', ''), ('a' * 40, '?? untracked'), ('a' * 40, ' M db/mysql/mysql.go')]:
            with self.subTest(head=head, dirty=dirty), patch.object(runner, 'git', side_effect=[str(Path('/candidate')), head, dirty]), self.assertRaises(ValueError):
                runner.candidate_identity(Path('/candidate'))

    def test_can_archive_another_exact_commit_without_changing_clean_source(self):
        selected = 'd' * 40
        with patch.object(runner, 'git', side_effect=['/candidate', 'a' * 40, '', runner.BASELINE_SHA, selected]) as git:
            self.assertEqual(runner.candidate_identity(Path('/candidate'), selected), selected)
            self.assertEqual(git.call_args.args[1:], ('rev-parse', selected + '^{commit}'))
            self.assertFalse(any('checkout' in call.args for call in git.call_args_list))
        with self.assertRaises(ValueError):
            runner.candidate_identity(Path('/candidate'), 'short')

    # capability_id: rainbond.upgrade.mysql-evidence-readiness
    def test_readiness_uses_final_tcp_and_database_select(self):
        arguments = runner.readiness_command('owned-container')
        self.assertIn('owned-container', arguments)
        command = arguments[-1]
        self.assertIn('--protocol=TCP', command)
        self.assertIn('acceptance_region', command)
        self.assertIn('SELECT 1', command)
        self.assertNotIn('mysqladmin', command)

    def healthy(self):
        return {'database_only': True, 'platform_deployed': False, 'database': 'mysql',
                'source_sha': 'a' * 40, 'startup_succeeded': True, 'required_schema_complete': True,
                'build_strategy_present': True, 'unique_index_columns': 'lang,version,build_strategy',
                'unique_index_unique': True, 'row_count': 107, 'duplicate_groups': 0,
                'custom_policy_preserved': True, 'policy_sha256': 'b' * 64}

    def phases(self):
        values = {name: self.healthy() for name in runner.PHASES}
        values['seed']['source_sha'] = runner.BASELINE_SHA
        values['seed']['row_count'] = 96
        values['seed']['policy_sha256'] = 'c' * 64
        denied = values['candidate-denied-index']
        denied.update(startup_succeeded=False, required_schema_complete=False,
                      unique_index_columns='', unique_index_unique=False)
        return values

    # capability_id: rainbond.upgrade.mysql-evidence-receipt
    def test_complete_requires_real_denial_no_seed_write_and_recovery(self):
        phases = self.phases()
        self.assertTrue(all(runner.evaluate(phases, 'a' * 40).values()))
        broken = copy.deepcopy(phases)
        broken['candidate-denied-index'].update(startup_succeeded=True, row_count=176, duplicate_groups=69)
        checks = runner.evaluate(broken, 'a' * 40)
        self.assertFalse(checks['ddl_denial_blocks_startup'])
        self.assertFalse(checks['denied_startup_did_not_write_seeds'])
        for phase, field, value in [('candidate-second', 'policy_sha256', 'd' * 64),
                                     ('candidate-recovered', 'required_schema_complete', False),
                                     ('candidate-first', 'source_sha', 'd' * 40),
                                     ('seed', 'platform_deployed', True)]:
            broken = copy.deepcopy(phases)
            broken[phase][field] = value
            self.assertFalse(all(runner.evaluate(broken, 'a' * 40).values()))
        self.assertFalse(all(runner.evaluate({}, 'a' * 40).values()))
        receipt = runner.make_receipt('a' * 40, 'sha256:' + 'e' * 64, 'f' * 64)
        self.assertEqual(receipt['kind'], 'rainbond-upgrade-mysql-evidence-v1')
        self.assertTrue(receipt['database_only'])
        self.assertFalse(receipt['platform_deployed'])
        self.assertFalse(receipt['complete'])
        self.assertNotIn('password', json.dumps(receipt))

    # capability_id: rainbond.upgrade.mysql-evidence-cleanup
    def test_cleanup_refuses_resources_without_this_runs_label(self):
        foreign = {'Config': {'Labels': {runner.RUN_LABEL: 'another-run'}}}
        with patch.object(runner, 'inspect_resource', return_value=foreign), patch.object(runner, 'command') as command:
            self.assertFalse(runner.remove_owned('container', 'test-container', 'this-run'))
            command.assert_not_called()
        own = {'Labels': {runner.RUN_LABEL: 'this-run'}}
        with patch.object(runner, 'inspect_resource', return_value=own), patch.object(runner, 'command', return_value='') as command:
            self.assertTrue(runner.remove_owned('volume', 'test-volume', 'this-run'))
            self.assertEqual(command.call_args.args[0], ['docker', 'volume', 'rm', 'test-volume'])

    # capability_id: rainbond.upgrade.mysql-evidence-privacy
    def test_subprocess_failure_never_echoes_raw_output(self):
        with patch.object(runner.subprocess, 'run') as run:
            run.return_value.returncode = 9
            run.return_value.stdout = 'sensitive-connection-string'
            run.return_value.stderr = 'sensitive-sql'
            with self.assertRaises(runner.CommandFailure) as failure:
                runner.command(['some-command'])
            self.assertNotIn('sensitive', str(failure.exception))
            self.assertEqual(failure.exception.exit_code, 9)


if __name__ == '__main__':
    unittest.main()
