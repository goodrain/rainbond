"""The public scanner origin uses one official endpoint and no credentials."""
import io
import os
import urllib.error
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import release


# capability_id: rainbond.release.public-scanner-origin
class PublicScannerReleaseTests(unittest.TestCase):
    def response(self, url):
        stream = io.BytesIO()
        stream.geturl = lambda: url
        return stream

    def test_stable_official_latest_link_returns_the_real_tag_without_auth(self):
        requests = []
        def opened(request, **kwargs):
            requests.append(request)
            return self.response('https://github.com/aquasecurity/trivy/releases/tag/v0.77.0')
        with patch.dict(os.environ, {'GH_TOKEN': 'auth-placeholder'}, clear=True), patch('release.urllib.request.build_opener', return_value=SimpleNamespace(open=opened)):
            self.assertEqual(release.public_scanner_release(), 'v0.77.0')
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].full_url, 'https://github.com/aquasecurity/trivy/releases/latest')
        self.assertIsNone(requests[0].get_header('Authorization'))

    def test_nonstable_tag_wrong_provider_or_query_is_rejected(self):
        for url in ('https://github.com/aquasecurity/trivy/releases/tag/v0.78.0-rc.1',
                    'https://unreviewed.invalid/aquasecurity/trivy/releases/tag/v0.77.0',
                    'http://github.com/aquasecurity/trivy/releases/tag/v0.77.0',
                    'https://github.com/aquasecurity/trivy/releases/tag/v0.77.0?unreviewed=1',
                    'https://github.com/aquasecurity/trivy/releases/latest'):
            with self.subTest(url=url), patch('release.urllib.request.build_opener', return_value=SimpleNamespace(open=lambda *a, **k: self.response(url))), self.assertRaises(ValueError):
                release.public_scanner_release()

    def test_redirect_handler_refuses_another_origin_before_fetch(self):
        handlers = []
        def opener(handler):
            handlers.append(handler)
            return SimpleNamespace(open=lambda *a, **k: self.response('https://github.com/aquasecurity/trivy/releases/tag/v0.77.0'))
        with patch('release.urllib.request.build_opener', side_effect=opener):
            release.public_scanner_release()
        request = release.urllib.request.Request('https://github.com/aquasecurity/trivy/releases/latest')
        with self.assertRaises(ValueError):
            handlers[0].redirect_request(request, None, 302, 'Found', {}, 'https://unreviewed.invalid/tag/v0.77.0')

    def test_http_failure_is_not_retried_and_private_diagnostics_are_suppressed(self):
        for status in (403, 404, 429, 503):
            error = urllib.error.HTTPError('https://github.com/aquasecurity/trivy/releases/latest', status, 'private-placeholder', {}, io.BytesIO(b'private-placeholder'))
            opened = unittest.mock.Mock(side_effect=error)
            with self.subTest(status=status), patch('release.urllib.request.build_opener', return_value=SimpleNamespace(open=opened)), self.assertRaises(ValueError) as failure:
                release.public_scanner_release()
            opened.assert_called_once()
            self.assertIn('HTTP ' + str(status), str(failure.exception))
            self.assertNotIn('private-placeholder', str(failure.exception))

    def test_transport_failure_has_no_raw_diagnostic(self):
        opened = unittest.mock.Mock(side_effect=urllib.error.URLError('private-placeholder'))
        with patch('release.urllib.request.build_opener', return_value=SimpleNamespace(open=opened)), self.assertRaises(ValueError) as failure:
            release.public_scanner_release()
        self.assertNotIn('private-placeholder', str(failure.exception))
