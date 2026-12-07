import base64
import copy
import tempfile
import unittest
import os
import json
from unittest.mock import patch
from pathlib import Path

import release_entry as entry
import release_intent as intent
from release_intent_test import fixture, prepared, observation, e2e_result


class MemoryAPI:
    def __init__(self):
        self.refs = {}
        self.objects = {}
        self.calls = []

    def __call__(self, method, path, body=None, missing=False):
        self.calls.append((method, path, body))
        suffix = path.split('/git/', 1)[1]
        if method == 'GET' and suffix.startswith('ref/'):
            key = suffix[4:]
            if key not in self.refs:
                return None
            return {'object': {'sha': self.refs[key]}}
        if method == 'POST' and suffix == 'refs':
            key = body['ref'][5:]
            if key in self.refs:
                raise entry.APIError(422)
            self.refs[key] = body['sha']
            return {}
        if method == 'PATCH':
            key = suffix[len('refs/'):]
            commit = self.objects[body['sha']]
            if commit['parents'] != [self.refs[key]]:
                raise entry.APIError(422)
            self.refs[key] = body['sha']
            return {}
        if method == 'POST':
            checksum = intent.sha(intent.canonical([suffix, body]))[:40]
            self.objects[checksum] = copy.deepcopy(body)
            return {'sha': checksum}
        key = suffix.split('/')[-1]
        result = copy.deepcopy(self.objects[key])
        if suffix.startswith('commits/'):
            result['tree'] = {'sha': result['tree']}
        return result


class EntryTests(unittest.TestCase):
    def scan_fixture(self, problem, conflict=False, repeats=1):
        memory = MemoryAPI()
        states = []
        journals = []
        for number in (1, 2):
            state, lock, manifest = fixture()
            if number == 2:
                state = intent.create('v6.11.2-release', state['repository'], '102', mode='test')
                parsed = json.loads(lock); parsed['release'] = state['version']; lock = intent.canonical(parsed)
                parsed = json.loads(manifest); parsed.update(release=state['version'], lock_sha256=intent.sha(lock)); manifest = intent.canonical(parsed)
            state = prepared(state, lock, manifest)
            if number == 1 and problem == 'e2e':
                state = entry.continuation.advance(state, observation(state))
                state['delivery'] = {'effect_id': state['effect']['id'], 'status': 'dispatched', 'run_id': '201'}
            journal = entry.Journal(memory, state['repository'], state['id'])
            journal.save(state, {'lock.json': lock, 'manifest.json': manifest})
            states.append(state); journals.append(journal)
        dispatches = []
        blocked_once = False
        def api(method, path, body=None, missing=False):
            nonlocal blocked_once
            if '/matching-refs/' in path:
                return [{'ref': 'refs/' + key} for key in memory.refs]
            if '/git/' in path:
                if conflict and method == 'PATCH' and states[0]['id'] in path and not blocked_once:
                    blocked_once = True
                    raise entry.APIError(422)
                return memory(method, path, body, missing)
            if path.endswith('/actions/runs/201'):
                return {'id': 201, 'run_attempt': 1, 'status': 'completed', 'conclusion': 'failure',
                        'event': 'workflow_dispatch', 'head_sha': '5' * 40,
                        'path': '.github/workflows/prerelease.yml', 'repository': {'full_name': 'goodrain/rainbond-e2e-tests'},
                        'display_title': 'cnb-e2e ' + states[0]['effect']['id']}
            if path.endswith('/actions/runs/300'):
                current = journals[1].load()['state']
                return {'id': 300, 'run_attempt': 1, 'status': 'in_progress', 'conclusion': None,
                        'event': 'workflow_dispatch', 'head_sha': '5' * 40,
                        'path': '.github/workflows/prerelease.yml', 'repository': {'full_name': 'goodrain/rainbond-e2e-tests'},
                        'display_title': 'cnb-e2e ' + current['effect']['id']}
            if method == 'POST' and path.endswith('/dispatches'):
                dispatches.append(body); return {'workflow_run_id': 300}
            if '/actions/workflows/' in path and '/runs?' in path:
                return {'workflow_runs': []}
            raise AssertionError('unexpected API route: ' + path)
        def observed(api, state, **kwargs):
            if state['id'] == states[0]['id']:
                if problem == 'missing': raise entry.APIError(404)
                value = observation(state)
                if problem == 'closed': value['reviews']['console'] = 'closed'
                if problem == 'changed': value['files']['rainbond']['hack/cnb-release/cnb-release.json'] = 'f' * 64
                return value
            return observation(state)
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            env = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_RUN_ID': '999', 'GITHUB_RUN_ATTEMPT': '1',
                   'GH_TOKEN': 'placeholder', 'CROSS_REPO_RELEASE_TOKEN': 'placeholder', 'E2E_READ_TOKEN': 'placeholder',
                   'GITHUB_STEP_SUMMARY': str(folder / 'summary')}
            with patch.object(entry, 'API', return_value=api), patch.object(entry, 'observe', observed), \
                 patch.dict(os.environ, env, clear=True), patch('sys.argv', ['release_entry.py', 'scan', '--output', str(folder)]):
                for _ in range(repeats):
                    with self.assertRaisesRegex(ValueError, 'scan completed'):
                        entry.main()
            report = json.loads((folder / 'scan.json').read_bytes())
            summary = (folder / 'summary').read_text()
        return memory, states, journals, dispatches, report, summary

    def test_failed_historical_e2e_does_not_starve_new_intent_and_never_redispatches(self):
        memory, states, journals, dispatches, report, summary = self.scan_fixture('e2e', repeats=2)
        self.assertEqual(len(dispatches), 1)
        self.assertEqual(dispatches[0]['inputs']['manifest_sha256'] if 'manifest_sha256' in dispatches[0]['inputs'] else intent.record(entry.decode(dispatches[0]['inputs']['release_context']))['manifest_sha256'], states[1]['candidate']['manifest_sha256'])
        old = journals[0].load()['state']
        self.assertIsNone(old['e2e'])
        self.assertEqual(old['last_scan']['status'], 'failed')
        self.assertEqual(old['last_scan']['code'], 'e2e_failed')
        self.assertEqual(old['last_scan']['run_id'], '201')
        self.assertEqual(journals[1].load()['state']['delivery']['run_id'], '300')
        self.assertEqual(report['failed'], 1)
        self.assertEqual(report['processed'], 1)
        self.assertIn('e2e_failed', summary)

    def test_missing_source_file_and_closed_pr_do_not_starve_next_version(self):
        for problem in ('missing', 'closed', 'changed'):
            with self.subTest(problem=problem):
                _, _, journals, dispatches, report, _ = self.scan_fixture(problem)
                self.assertEqual(len(dispatches), 1)
                self.assertEqual(journals[1].load()['state']['delivery']['run_id'], '300')
                error = journals[0].load()['state']['last_scan']
                self.assertEqual(error['status'], 'blocked')
                self.assertEqual(error['code'], {'missing': 'github_api', 'closed': 'review_closed', 'changed': 'candidate_changed'}[problem])
                if problem == 'missing': self.assertEqual(error['http_status'], 404)
                self.assertEqual(report['failed'], 1)

    def test_audit_cas_conflict_is_observable_without_force_or_blocking_new_intent(self):
        memory, _, journals, dispatches, report, _ = self.scan_fixture('missing', conflict=True)
        self.assertEqual(len(dispatches), 1)
        self.assertEqual(journals[1].load()['state']['delivery']['run_id'], '300')
        first = report['intents'][0]
        self.assertFalse(first['audit_saved'])
        self.assertEqual(first['audit_error'], 'journal_conflict')
        self.assertTrue(all(call[2]['force'] is False for call in memory.calls if call[0] == 'PATCH'))

    def test_old_cli_version_only_creates_a_production_intent(self):
        api = MemoryAPI()
        with tempfile.TemporaryDirectory() as directory:
            env = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_RUN_ID': '100',
                   'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': 'e' * 40,
                   'GH_TOKEN': 'placeholder', 'GITHUB_OUTPUT': str(Path(directory) / 'output')}
            with patch.object(entry, 'API', return_value=api), patch.dict(os.environ, env, clear=True), \
                 patch('sys.argv', ['release_entry.py', 'start', '--version', 'v6.11.1-release']):
                entry.main()
            identity = intent.create('v6.11.1-release', env['GITHUB_REPOSITORY'], '100')['id']
            state = entry.Journal(api, env['GITHUB_REPOSITORY'], identity).load()['state']
            self.assertEqual(state['mode'], 'production')
            with self.assertRaises(ValueError):
                intent.resume(state, state['version'], state['repository'], 'test')
    def test_saved_e2e_attempt_cannot_survive_a_failed_or_in_progress_rerun(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        state = entry.continuation.advance(state, observation(state))
        state['e2e'] = e2e_result(state)
        run = {'id': 200, 'run_attempt': 1, 'status': 'completed', 'conclusion': 'success',
               'head_sha': '5' * 40, 'event': 'workflow_dispatch',
               'path': '.github/workflows/prerelease.yml',
               'repository': {'full_name': 'goodrain/rainbond-e2e-tests'}}
        entry.verify_current_e2e(lambda *a: run, state)
        for patch_values in [{'run_attempt': 2}, {'status': 'in_progress'}, {'conclusion': 'failure'}]:
            with self.assertRaises(ValueError):
                entry.verify_current_e2e(lambda *a: dict(run, **patch_values), state)

    def test_cli_start_pin_finalize_scan_and_gate_resume_the_original_request(self):
        api = MemoryAPI()
        state, lock, manifest = fixture()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'lock').write_bytes(lock)
            (root / 'manifest').write_bytes(manifest)
            environment = {'GITHUB_REPOSITORY': state['repository'], 'GITHUB_RUN_ID': '100',
                           'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': 'e' * 40,
                           'GH_TOKEN': 'placeholder', 'E2E_READ_TOKEN': 'placeholder', 'GITHUB_OUTPUT': str(root / 'output')}
            def cli(command, *args):
                with patch.object(entry, 'API', return_value=api), patch.object(entry, 'observe', return_value=observed), \
                     patch.object(entry, 'verify_current_e2e'), \
                     patch.dict(os.environ, environment, clear=True), patch.object(entry, 'find_run', return_value=None), \
                     patch('sys.argv', ['release_entry.py', command, '--version', state['version'], '--mode', 'test', *args]):
                    entry.main()
            observed = {}
            cli('start')
            cli('start')
            cli('pin-lock', '--lock', str(root / 'lock'))
            cli('restore-lock', '--lock', str(root / 'restored'))
            self.assertEqual((root / 'restored').read_bytes(), lock)
            cli('prepared', '--lock', str(root / 'lock'), '--manifest', str(root / 'manifest'),
                '--platform-pr', '12', '--console-pr', '23')
            journal = entry.Journal(api, state['repository'], state['id'])
            state = journal.load()['state']
            observed = observation(state)
            observed.pop('e2e_contract')
            original_api = api.__call__
            def scan_api(method, path, body=None, missing=False):
                if '/matching-refs/' in path:
                    return [{'ref': 'refs/heads/' + entry.PREFIX + state['id']}]
                return original_api(method, path, body, missing)
            with patch.object(entry, 'API', return_value=scan_api), patch.object(entry, 'observe', return_value=observed), \
                 patch.dict(os.environ, environment, clear=True), patch('sys.argv', ['release_entry.py', 'scan']):
                entry.main()
            self.assertEqual(journal.load()['state']['phase'], 'blocked_e2e_contract')
            state = entry.reconcile(journal, observation(state))
            good = observation(state)
            good['e2e'] = e2e_result(state)
            entry.reconcile(journal, good)
            observed = observation(state)
            environment['CONTINUATION_ID'] = state['id']
            cli('gate')
            self.assertIn('rainbond=' + '1' * 40, (root / 'output').read_text())
            environment['CONTINUATION_ID'] = 'f' * 64
            with self.assertRaises(ValueError):
                cli('gate')

    def test_api_is_fixed_host_bounded_and_never_follows_redirects(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self, limit): return b'{"ok":true}'
        class Opener:
            def open(self, request, timeout):
                self.request = request
                return Response()
        opener = Opener()
        api = entry.API('placeholder')
        with patch.object(entry.urllib.request, 'build_opener', return_value=opener):
            self.assertEqual(api('GET', 'repos/goodrain/rainbond'), {'ok': True})
            self.assertEqual(opener.request.full_url, 'https://api.github.com/repos/goodrain/rainbond')
            self.assertIsNone(entry.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://elsewhere.invalid'))
        for path in ['https://elsewhere.invalid', 'repos/../secrets', 'repos/x\\evil']:
            with self.assertRaises(ValueError):
                api('GET', path)
        with self.assertRaises(ValueError):
            entry.API('')

    def test_observer_reads_merged_generated_files_at_exact_main_and_contract_source(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        calls = []
        def api(method, path, body=None, missing=False):
            calls.append(path)
            if '/commits/main' in path:
                return {'sha': 'a' * 40}
            if '/pulls/' in path:
                repo = '/'.join(path.split('/')[1:3])
                return {'base': {'repo': {'full_name': repo}, 'ref': 'main'},
                        'head': {'ref': 'codex/cnb-release-' + state['version']}, 'merged': True}
            if 'release-continuation.json' in path:
                return None
            data = b'{"fixture":true}\n'
            return {'type': 'file', 'encoding': 'base64', 'size': len(data),
                    'content': base64.b64encode(data).decode()}
        observed = entry.observe(api, state)
        self.assertIsNone(observed['e2e_contract'])
        self.assertEqual(observed['reviews'], {'rainbond': 'merged', 'console': 'merged'})
        self.assertTrue(all('?ref=' + 'a' * 40 in p for p in calls if '/contents/' in p))

    def test_find_correlated_run_never_chooses_arbitrary_latest_success(self):
        state, lock, manifest = fixture()
        state = entry.continuation.advance(prepared(state, lock, manifest), observation(prepared(state, lock, manifest)))
        row = {'id': 8, 'display_title': 'cnb-e2e ' + state['effect']['id'],
               'head_sha': '5' * 40, 'path': '.github/workflows/prerelease.yml',
               'repository': {'full_name': 'goodrain/rainbond-e2e-tests'},
               'event': 'workflow_dispatch'}
        self.assertEqual(entry.find_run(lambda *a, **k: {'workflow_runs': [row]}, state)['id'], 8)
        other = dict(row, display_title='nightly success')
        self.assertIsNone(entry.find_run(lambda *a, **k: {'workflow_runs': [other]}, state))
        with self.assertRaises(ValueError):
            entry.find_run(lambda *a, **k: {'workflow_runs': [row, row]}, state)
        row['head_sha'] = '6' * 40
        with self.assertRaises(ValueError):
            entry.find_run(lambda *a, **k: {'workflow_runs': [row]}, state)

    def test_read_proof_binds_trusted_run_metadata_and_does_not_copy_other_secrets(self):
        run = {'id': 8, 'run_attempt': 2, 'status': 'completed', 'conclusion': 'success',
               'event': 'workflow_dispatch', 'path': '.github/workflows/prerelease.yml',
               'head_sha': '5' * 40, 'repository': {'full_name': 'goodrain/rainbond-e2e-tests'}}
        def command(argv, **kwargs):
            self.assertNotIn('CNB_TRANSFER_SSH_PORT', kwargs['env'])
            self.assertEqual(kwargs['env']['GH_TOKEN'], 'placeholder-test-credential')
            kwargs['stdout'].write(('CNB-E2E-RESULT-AP: ' + entry.encode(b'{"run":{"id":"forged"}}') + '\n').encode())
        with patch.object(entry.subprocess, 'run', command):
            result = entry.read_proof(run, 'placeholder-test-credential')
        self.assertEqual(result['run']['id'], '8')
        self.assertEqual(result['run']['attempt'], 2)

    def test_dispatch_uses_fixed_workflow_exact_code_source_and_forbids_test_publication(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        state = entry.continuation.advance(state, observation(state))
        calls = []
        entry.dispatch(lambda *a: calls.append(a), state, state['effect'])
        self.assertEqual(calls[0][2]['ref'], 'main')
        self.assertEqual(calls[0][2]['inputs']['keep'], 'false')
        context = intent.record(entry.decode(calls[0][2]['inputs']['release_context']))
        self.assertEqual(context, {key: state['effect']['inputs'][key]
                                  for key in ('manifest_sha256', 'lock_sha256', 'binding_sha256')})
        self.assertEqual(len(calls[0][2]['inputs']), 10)
        self.assertTrue(calls[0][2]['return_run_details'])
        with self.assertRaises(ValueError):
            entry.dispatch(lambda *a: self.fail('publication'), state, {'kind': 'release'})

    def test_journal_preserves_original_bytes_and_rejects_concurrent_writer(self):
        api = MemoryAPI()
        state, lock, manifest = fixture()
        journal = entry.Journal(api, state['repository'], state['id'])
        self.assertIsNone(journal.load())
        revision = journal.save(state, {'lock.json': lock, 'manifest.json': manifest})
        loaded = journal.load()
        self.assertEqual(loaded['state'], state)
        self.assertEqual(loaded['files']['manifest.json'], manifest)
        self.assertEqual(loaded['revision'], revision)
        newer = copy.deepcopy(state)
        newer['phase'] = 'preparing'
        journal.save(newer, loaded['files'], expected=revision)
        with self.assertRaises(entry.APIError):
            journal.save(state, loaded['files'], expected=revision)
        patches = [c for c in api.calls if c[0] == 'PATCH']
        self.assertTrue(all(c[2]['force'] is False for c in patches))

    def test_journal_rejects_unknown_or_executable_paths(self):
        state, _, _ = fixture()
        journal = entry.Journal(MemoryAPI(), state['repository'], state['id'])
        for path in ['../state.json', '.github/workflows/x.yml', 'script.py']:
            with self.assertRaises(ValueError):
                journal.save(state, {path: b'{}'})

    def test_outbox_claim_prevents_duplicate_dispatch_and_ambiguous_retry(self):
        api = MemoryAPI()
        state, _, _ = fixture()
        state = entry.continuation.advance(state, {})
        journal = entry.Journal(api, state['repository'], state['id'])
        journal.save(state, {})
        calls = []
        def dispatch(effect):
            calls.append(effect)
            raise TimeoutError('response lost')
        with self.assertRaises(TimeoutError):
            entry.deliver(journal, dispatch)
        self.assertEqual(journal.load()['state']['delivery']['status'], 'claimed')
        self.assertFalse(entry.deliver(journal, dispatch))
        self.assertEqual(len(calls), 1)

    def test_dispatch_receipt_is_persisted_once(self):
        api = MemoryAPI()
        state, _, _ = fixture()
        state = entry.continuation.advance(state, {})
        journal = entry.Journal(api, state['repository'], state['id'])
        journal.save(state, {})
        self.assertTrue(entry.deliver(journal, lambda e: {'workflow_run_id': 300}))
        self.assertFalse(entry.deliver(journal, lambda e: self.fail('duplicate')))
        self.assertEqual(journal.load()['state']['delivery']['run_id'], '300')

    def test_scan_recovers_review_and_stops_when_e2e_contract_missing(self):
        api = MemoryAPI()
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        journal = entry.Journal(api, state['repository'], state['id'])
        journal.save(state, {'lock.json': lock, 'manifest.json': manifest})
        observed = observation(state)
        observed.pop('e2e_contract')
        result = entry.reconcile(journal, observed)
        self.assertEqual(result['phase'], 'blocked_e2e_contract')
        self.assertEqual(journal.load()['files']['manifest.json'], manifest)

    def test_safe_payload_keeps_digits_out_and_checks_byte_identity(self):
        data = b'{"sha":"02ac6422","bytes":340577}\n'
        encoded = entry.encode(data)
        self.assertLessEqual(set(encoded), set('ABCDEFGHIJKLMNOP'))
        self.assertEqual(entry.decode(encoded), data)
        for invalid in ['***', 'AA1A', 'A', 'Q' * 4]:
            with self.assertRaises(ValueError):
                entry.decode(invalid)

    def test_offline_scenario_exercises_review_e2e_restore_and_test_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            report = entry.acceptance(Path(folder))
            self.assertEqual(report['phase'], 'test_verified')
            self.assertFalse(report['formal_publication'])
            self.assertTrue(report['duplicate_dispatch_prevented'])
            self.assertEqual(report['evidence_kind'], 'local-simulated-effects')


if __name__ == '__main__':
    unittest.main()
