import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import payload


# capability_id: rainbond.release.cnb-payload
class PayloadTests(unittest.TestCase):
    def test_lossless_json_roundtrip_is_deterministic(self):
        value = json.dumps({'java': '17', 'source': 'a' * 40}).encode()
        self.assertEqual(payload.encode(value), payload.encode(value))
        self.assertEqual(payload.decode(payload.encode(value)), value)

    def test_invalid_or_oversized_records_are_rejected(self):
        for value in (b'not-json', b'x' * (payload.LIMIT + 1)):
            with self.assertRaises(ValueError):
                payload.encode(value)
        with self.assertRaises(ValueError):
            payload.decode('!not-base64!')

    def test_emit_and_restore_use_job_output_and_explicit_input(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, output = root / 'lock.json', root / 'output'
            source.write_text('{"fixed":true}')
            with patch('sys.argv', ['payload.py', 'emit', '--file', str(source), '--log-lock']), patch.dict(os.environ, {'GITHUB_OUTPUT': str(output)}), patch('sys.stdout', new_callable=io.StringIO) as log:
                payload.main()
            value = output.read_text().strip().split('=', 1)[1]
            self.assertIn('CNB-LOCK-PAYLOAD: ', log.getvalue())
            restored = root / 'nested/restored.json'
            with patch('sys.argv', ['payload.py', 'restore', '--file', str(restored)]), patch.dict(os.environ, {'CNB_PAYLOAD': value}):
                payload.main()
            self.assertEqual(source.read_bytes(), restored.read_bytes())
