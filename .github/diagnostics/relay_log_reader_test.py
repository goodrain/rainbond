import copy
import io
import json
import unittest
import urllib.error

import relay_log_reader as reader


class Response(io.BytesIO):
    def __init__(self, body=b'', status=200, headers=None):
        super().__init__(body)
        self.status, self.headers = status, headers or {}


class ReaderBoundaryTests(unittest.TestCase):
    def identities(self):
        return ({'id': reader.RUN, 'run_attempt': reader.ATTEMPT, 'head_sha': reader.SOURCE, 'path': reader.WORKFLOW,
            'repository': {'full_name': reader.REPOSITORY}, 'head_repository': {'full_name': reader.REPOSITORY},
            'status': 'completed', 'conclusion': 'failure'},
            {'id': reader.JOB, 'run_id': reader.RUN, 'run_attempt': reader.ATTEMPT, 'head_sha': reader.SOURCE,
             'name': 'dependencies-amd64', 'status': 'completed', 'conclusion': 'failure'})

    def test_other_run_attempt_source_job_and_repository_rejected(self):
        run, job = self.identities()
        reader.verify_identity(run, job)
        for obj, key, changed in ((run, 'id', 1), (run, 'run_attempt', 99), (run, 'head_sha', 'wrong'),
                (run, 'repository', {'full_name': 'other/repo'}), (job, 'id', 1), (job, 'run_attempt', 99),
                (job, 'head_sha', 'wrong'), (job, 'name', 'other')):
            before = copy.deepcopy(obj[key]); obj[key] = changed
            with self.subTest(key=key), self.assertRaises(reader.ReaderFailure):
                reader.verify_identity(run, job)
            obj[key] = before

    def test_raw_canary_fields_and_unvalidated_enums_never_escape(self):
        value = {'phase': 'gha_raw_fetch', 'state': 'phase_completed', 'runner': 'gha', 'architecture': 'amd64',
            'duration_ms': 1400000, 'bytes': 0, 'success': False, 'password': 'PRIVATE_CANARY',
            'url': 'https://example.test/?secret=PRIVATE_CANARY', 'error': 'PRIVATE_CANARY'}
        text = 'time ' + json.dumps(value) + '\n' + json.dumps({'stage': 'server_preparation_failed', 'exit_code': 2, 'message': 'PRIVATE_CANARY'})
        text += '\n' + json.dumps({'kind': 'original_plan_failure_site', 'exception_type': 'PRIVATE_CANARY',
            'source_functions': [{'function': 'PRIVATE_CANARY', 'line': 7}], 'http_status': 'PRIVATE_CANARY'})
        result = reader.projection(text)
        self.assertEqual(result['failed_phases'][0]['phase'], 'gha_raw_fetch')
        self.assertEqual(result['failure_records'], [{'stage': 'server_preparation_failed', 'exit_code': 2}])
        self.assertNotIn('PRIVATE_CANARY', json.dumps(result))
        self.assertNotIn('https://', json.dumps(result))

    def test_api_authorization_is_never_forwarded_to_signed_log(self):
        received_api, received_download = [], []
        class Api:
            def open(self, request, **kwargs):
                received_api.append(request)
                return Response(status=302, headers={'Location': 'https://fixture.blob.core.windows.net/a?signature=PRIVATE_CANARY'})
        class Anonymous:
            def open(self, request, **kwargs):
                received_download.append(request)
                return Response(b'existing log fixture')
        self.assertEqual(reader.read_log('AUTH_CANARY_NOT_REAL', Api(), Anonymous()), 'existing log fixture')
        self.assertIn('Authorization', received_api[0].headers)
        self.assertNotIn('Authorization', received_download[0].headers)
        self.assertNotIn('AUTH_CANARY', str(received_download[0].headers))

    def test_redirect_targets_credentials_fragments_and_private_hosts_rejected(self):
        for value in ('http://fixture.blob.core.windows.net/a', 'https://localhost/a',
                'https://fixture.blob.core.windows.net.evil.test/a', 'https://user@fixture.blob.core.windows.net/a',
                'https://fixture.blob.core.windows.net/a#fragment', 'https://fixture.blob.core.windows.net:444/a'):
            with self.subTest(value=value):
                self.assertFalse(reader.safe_redirect(value))

    def test_receiver_failure_label_is_fixed_enum_and_raw_details_excluded(self):
        value = {'stage': 'artifact_handoff_failed', 'phase': 'range_response',
            'exit_code': 2, 'detail': 'PRIVATE_CANARY', 'url': 'https://private.invalid/?PRIVATE_CANARY'}
        result = reader.projection(json.dumps(value))
        self.assertEqual(result['failure_records'], [{'stage': 'artifact_handoff_failed', 'phase': 'range_response', 'exit_code': 2}])
        self.assertNotIn('PRIVATE_CANARY', json.dumps(result))

    def test_log_size_is_bounded_before_parsing(self):
        class Api:
            def open(self, request, **kwargs):
                return Response(status=302, headers={'Location': 'https://fixture.blob.core.windows.net/a'})
        class Anonymous:
            def open(self, request, **kwargs):
                return Response(b'x' * (reader.MAX_LOG + 1))
        with self.assertRaises(reader.ReaderFailure) as error:
            reader.read_log('AUTH_CANARY_NOT_REAL', Api(), Anonymous())
        self.assertEqual(error.exception.stage, 'log_size_or_format')

    def test_http_failure_does_not_include_response_or_headers(self):
        class Api:
            def open(self, request, **kwargs):
                raise urllib.error.HTTPError(request.full_url, 403, 'PRIVATE_CANARY', {'Secret': 'PRIVATE_CANARY'}, io.BytesIO(b'PRIVATE_CANARY'))
        with self.assertRaises(reader.ReaderFailure) as error:
            reader.api('/actions/jobs/' + str(reader.JOB), 'AUTH_CANARY_NOT_REAL', Api())
        self.assertEqual(error.exception.status, 403)
        self.assertNotIn('PRIVATE_CANARY', str(error.exception))


if __name__ == '__main__':
    unittest.main()
