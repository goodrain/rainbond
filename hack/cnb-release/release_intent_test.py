import copy
import json
import unittest

import continuation
import release_intent as intent


def fixture(mode='test'):
    state = intent.create('v6.11.1-release', 'goodrain/rainbond', '100', mode=mode)
    lock = intent.canonical({'release': state['version'], 'snapshot': 'a' * 16})
    manifest = intent.canonical({
        'release': state['version'], 'snapshot': 'a' * 16,
        'lock_sha256': intent.sha(lock),
        'generated_files': {'util/constants/cnb_release_generated.go': 'c' * 64},
        'console_generated_files': {'console/utils/cnb_build.py': 'd' * 64},
    })
    return state, lock, manifest


def prepared(state, lock, manifest):
    return intent.prepared(state, lock, manifest, {'rainbond': 12, 'console': 23},
                           {'id': '101', 'attempt': 1, 'source': 'e' * 40})


def observation(state):
    return {
        'reviews': {'rainbond': 'merged', 'console': 'merged'},
        'mains': {role: char * 40 for role, char in
                  [('rainbond', '1'), ('console', '2'), ('ui', '3'), ('operator', '4')]},
        'files': copy.deepcopy(state['candidate']['files']),
        'e2e_contract': {
            'schema_version': 2, 'request_context': 'gzip-ap-v1', 'repository': 'goodrain/rainbond-e2e-tests',
            'workflow': '.github/workflows/prerelease.yml', 'source': '5' * 40,
            'exact_commits': True, 'request_correlation': True,
            'restoration_required': True, 'manifest_binding': True,
            'environment': 'e2e-shared-env',
        },
    }


def e2e_result(state):
    return {
        'schema_version': 1, 'request_id': state['effect']['id'],
        'binding_sha256': state['binding_sha256'],
        'manifest_sha256': state['candidate']['manifest_sha256'],
        'lock_sha256': state['lock']['sha256'],
        'sources': {role: state['sources'][role] for role in ('rainbond', 'console', 'ui')},
        'suite': 'full', 'test_cmd': 'pnpm test:full',
        'skip_region': False, 'skip_console': False, 'keep': False,
        'result': 'success', 'restore': 'success',
        'suite_executed': True, 'test_exit_code': 0, 'restore_exit_code': 0, 'script_exit_code': 0,
        'environment': 'e2e-shared-env',
        'run': {'id': '200', 'attempt': 1, 'event': 'workflow_dispatch',
                'status': 'completed', 'conclusion': 'success',
                'repository': 'goodrain/rainbond-e2e-tests',
                'path': '.github/workflows/prerelease.yml', 'head_sha': '5' * 40},
        'image_proof_sha256': '9' * 64,
    }


class IntentTests(unittest.TestCase):
    def test_finalize_retry_keeps_original_producer_and_continuation_progress(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        running = continuation.advance(state, observation(state))
        retried = intent.prepared(running, lock, manifest, {'rainbond': 12, 'console': 23},
                                  {'id': '102', 'attempt': 2, 'source': 'e' * 40})
        self.assertEqual(retried, running)

    def test_newer_full_e2e_invalidates_saved_success_and_resumes_with_new_request(self):
        state, lock, manifest = fixture('production')
        state = prepared(state, lock, manifest)
        observed = observation(state)
        running = continuation.advance(state, observed)
        observed['e2e'] = e2e_result(running)
        passed = continuation.advance(running, observed)
        observed['latest_e2e_run'] = {'id': '999', 'attempt': 1}
        next_state = continuation.advance(passed, observed)
        self.assertEqual(next_state['effect']['kind'], 'e2e')
        self.assertNotEqual(next_state['effect']['id'], running['effect']['id'])
        self.assertIsNone(next_state['e2e'])

    def test_new_request_and_retry_keep_original_identity_and_mode(self):
        state, _, _ = fixture()
        self.assertEqual(state, intent.resume(state, state['version'], state['repository'], 'test'))
        for args in [('v6.11.2-release', state['repository'], 'test'),
                     (state['version'], state['repository'], 'production')]:
            with self.assertRaises(ValueError):
                intent.resume(state, *args)

    def test_reject_invalid_input_before_any_effect(self):
        for version in ['latest', 'v1.2.3-release\n', '$(id)', '../v1.2.3-release']:
            with self.assertRaises(ValueError):
                intent.create(version, 'goodrain/rainbond', '1')
        with self.assertRaises(ValueError):
            intent.create('v1.2.3-release', 'evil/../repo', '1')

    def test_same_version_reuses_first_lock_even_after_failed_prepare(self):
        state, lock, _ = fixture()
        state = intent.pin_lock(state, lock)
        self.assertEqual(intent.pin_lock(state, lock), state)
        with self.assertRaisesRegex(ValueError, 'immutable lock'):
            intent.pin_lock(state, lock + b' ')
        action = continuation.advance(state, {})['effect']
        self.assertEqual(action['kind'], 'prepare')
        self.assertEqual(action['inputs']['lock_sha256'], intent.sha(lock))

    def test_finalize_bytes_are_bound_and_never_reserialized(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        self.assertEqual(state['candidate']['manifest_sha256'], intent.sha(manifest))
        with self.assertRaises(ValueError):
            prepared(state, lock, manifest + b' ')
        broken = json.loads(manifest)
        broken['lock_sha256'] = 'b' * 64
        with self.assertRaises(ValueError):
            prepared(fixture()[0], lock, intent.canonical(broken))

    def test_review_wait_does_not_dispatch_e2e(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        observed = observation(state)
        observed['reviews']['console'] = 'open'
        result = continuation.advance(state, observed)
        self.assertEqual(result['phase'], 'review')
        self.assertIsNone(result['effect'])

    def test_closed_review_and_mutated_final_bytes_fail(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        for mutate in [lambda o: o['reviews'].update(console='closed'),
                       lambda o: o['files']['rainbond'].update({'hack/cnb-release/cnb-release.json': 'f' * 64}),
                       lambda o: o['files']['console'].update({'console/utils/cnb_build.py': 'f' * 64})]:
            observed = observation(state)
            mutate(observed)
            with self.assertRaises(ValueError):
                continuation.advance(state, observed)

    def test_existing_e2e_workflow_contract_is_insufficient(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        observed = observation(state)
        observed['e2e_contract']['exact_commits'] = False
        result = continuation.advance(state, observed)
        self.assertEqual(result['phase'], 'blocked_e2e_contract')
        self.assertIsNone(result['effect'])
        observed['e2e_contract']['exact_commits'] = True
        observed['e2e_contract']['schema_version'] = 1
        legacy = continuation.advance(state, observed)
        self.assertEqual(legacy['phase'], 'blocked_e2e_contract')

    def test_auto_resume_after_reviews_and_duplicate_event_is_idempotent(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        observed = observation(state)
        started = continuation.advance(state, observed)
        self.assertEqual(started['effect']['kind'], 'e2e')
        self.assertEqual(started, continuation.advance(started, observed))
        self.assertFalse(started['effect']['inputs']['keep'])
        self.assertEqual(started['effect']['inputs']['rainbond_branch'], '1' * 40)

    def test_source_changes_invalidate_pass_and_trigger_exact_new_e2e(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        observed = observation(state)
        running = continuation.advance(state, observed)
        observed['e2e'] = e2e_result(running)
        passed = continuation.advance(running, observed)
        self.assertEqual(passed['phase'], 'test_verified')
        observed['mains']['ui'] = '7' * 40
        fresh = continuation.advance(passed, observed)
        self.assertEqual(fresh['effect']['kind'], 'e2e')
        self.assertNotEqual(fresh['binding_sha256'], passed['binding_sha256'])
        self.assertIsNone(fresh['e2e'])

    def test_e2e_rejects_wrong_workflow_old_request_or_incomplete_restore(self):
        state, lock, manifest = fixture()
        state = prepared(state, lock, manifest)
        observed = observation(state)
        running = continuation.advance(state, observed)
        for field, value in [('manifest_sha256', 'a' * 64), ('restore', 'failure'),
                             ('suite', 'fast'), ('keep', True), ('skip_region', True),
                             ('request_id', 'a' * 64), ('image_proof_sha256', ''),
                             ('result', 'failure')]:
            with self.subTest(field=field):
                observed['e2e'] = e2e_result(running)
                observed['e2e'][field] = value
                with self.assertRaises(ValueError):
                    continuation.advance(running, observed)
        for field, value in [('head_sha', '6' * 40), ('conclusion', 'failure'),
                             ('event', 'pull_request'), ('path', 'evil.yml')]:
            observed['e2e'] = e2e_result(running)
            observed['e2e']['run'][field] = value
            with self.assertRaises(ValueError):
                continuation.advance(running, observed)

    def test_production_continuation_preserves_approvals_test_mode_stops(self):
        for mode in ['test', 'production']:
            state, lock, manifest = fixture(mode)
            state = prepared(state, lock, manifest)
            observed = observation(state)
            running = continuation.advance(state, observed)
            observed['e2e'] = e2e_result(running)
            verified = continuation.advance(running, observed)
            if mode == 'test':
                self.assertIsNone(verified['effect'])
                self.assertEqual(verified['phase'], 'test_verified')
            else:
                self.assertEqual(verified['effect']['kind'], 'release')
                self.assertEqual(verified['effect']['inputs']['approvals'], ['release-go', 'release-publish'])


if __name__ == '__main__':
    unittest.main()
