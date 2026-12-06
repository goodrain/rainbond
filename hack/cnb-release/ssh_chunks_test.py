import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import ssh_receiver as receiver
import ssh_chunks as chunk_transport


def sha(body): return hashlib.sha256(body).hexdigest()


class DurableChunkTests(unittest.TestCase):
    def test_real_protocol_resumes_only_missing_chunks_and_reuses_verified_final_file(self):
        body = hashlib.shake_256(b'public incremental transport fixture').digest(receiver.CHUNK * 3 + 37)
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as temporary:
            root = Path(temporary); cache = root / 'cache'; source = root / 'source'; source.write_bytes(body)
            store = receiver.Store(cache, reserve_bytes=0)
            start = store.begin(sha(body), len(body))
            self.assertEqual(start['offset'], 0)
            ack = store.put(0, body[:receiver.CHUNK], sha(body[:receiver.CHUNK]))
            self.assertEqual(ack['offset'], receiver.CHUNK)
            store.close()  # A previous SSH session ended; durable prefix remains.
            process = subprocess.Popen([sys.executable, '-B', str(Path(receiver.__file__)), '--root', str(cache), '--reserve-bytes', '0'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                result = chunk_transport.send_file(process, source, sha(body), len(body), timeout=5)
            finally:
                process.stdin.close(); process.wait(timeout=5)
                errors = process.stderr.read(); process.stdout.close(); process.stderr.close()
            self.assertEqual(process.returncode, 0, errors)
            self.assertEqual(result['resume_bytes'], receiver.CHUNK)
            self.assertEqual(result['uploaded_bytes'], len(body) - receiver.CHUNK)
            self.assertEqual((cache / 'blobs/sha256' / sha(body)).read_bytes(), body)
            store = receiver.Store(cache, reserve_bytes=0)
            cached = store.begin(sha(body), len(body))
            self.assertEqual(cached['state'], 'cached')
            self.assertEqual(cached['offset'], len(body))
            store.close()

    def test_truncated_wire_chunk_never_becomes_acknowledged_disk_bytes(self):
        body = b'x' * receiver.CHUNK
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as temporary:
            cache = Path(temporary) / 'cache'
            wire = (json.dumps({'op': 'begin', 'sha256': sha(body), 'size': len(body)}).encode() + b'\n'
                    + json.dumps({'op': 'chunk', 'offset': 0, 'size': len(body), 'sha256': sha(body)}).encode() + b'\n' + body[:100])
            process = subprocess.run([sys.executable, '-B', receiver.__file__, '--root', str(cache), '--reserve-bytes', '0'], input=wire, capture_output=True, timeout=5)
            self.assertNotEqual(process.returncode, 0)
            self.assertEqual((cache / 'partial' / (sha(body) + '.part')).stat().st_size, 0)
            self.assertFalse((cache / 'blobs/sha256' / sha(body)).exists())

    def test_corrupt_chunk_wrong_offset_and_wrong_final_digest_fail_without_overwrite(self):
        body = b'x' * receiver.CHUNK
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as temporary:
            cache = Path(temporary) / 'cache'; store = receiver.Store(cache, reserve_bytes=0)
            store.begin(sha(body), len(body))
            with self.assertRaises(ValueError): store.put(1, body, sha(body))
            with self.assertRaises(ValueError): store.put(0, body, '0' * 64)
            self.assertEqual(store.offset, 0)
            store.close()
            store = receiver.Store(cache, reserve_bytes=0)
            store.begin('a' * 64, len(body)); store.put(0, body, sha(body))
            with self.assertRaises(ValueError): store.finish()
            self.assertFalse((cache / 'blobs/sha256' / ('a' * 64)).exists())
            store.close()

    def test_own_partial_tail_is_truncated_to_last_complete_chunk_on_resume(self):
        body = b'x' * (receiver.CHUNK * 2)
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as temporary:
            cache = Path(temporary) / 'cache'; store = receiver.Store(cache, reserve_bytes=0)
            store.begin(sha(body), len(body)); store.put(0, body[:receiver.CHUNK], sha(body[:receiver.CHUNK])); store.close()
            part = cache / 'partial' / (sha(body) + '.part')
            with part.open('ab') as stream: stream.write(b'crash-tail')
            store = receiver.Store(cache, reserve_bytes=0); state = store.begin(sha(body), len(body))
            self.assertEqual(state['offset'], receiver.CHUNK)
            self.assertEqual(part.stat().st_size, receiver.CHUNK)
            store.close()

    def test_links_invalid_hash_existing_bad_cas_and_low_disk_are_rejected(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as temporary:
            root = Path(temporary); (root / 'real').mkdir(); (root / 'linked').symlink_to(root / 'real', target_is_directory=True)
            with self.assertRaises(ValueError): receiver.Store(root / 'linked')
            store = receiver.Store(root / 'cache', reserve_bytes=0)
            with self.assertRaises(ValueError): store.begin('../bad', 1)
            store.close()
            final = root / 'cache/blobs/sha256' / ('a' * 64); final.write_bytes(b'bad')
            store = receiver.Store(root / 'cache', reserve_bytes=0)
            with self.assertRaises(ValueError): store.begin('a' * 64, 3)
            self.assertEqual(final.read_bytes(), b'bad'); store.close()
            store = receiver.Store(root / 'cache2', reserve_bytes=1024)
            with patch.object(receiver, 'free_bytes', return_value=0), self.assertRaises(ValueError): store.begin('b' * 64, 1)
            store.close()


if __name__ == '__main__': unittest.main()
