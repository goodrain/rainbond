import hashlib,unittest
import offline_wire as w


class WireTests(unittest.TestCase):
    def test_short_numeric_mask_cannot_change_encoded_reference_or_original_request_bytes(self):
        raw=b'{\n "artifact_id": 22222222, "unchanged": true\n}\n';digest=hashlib.sha256(raw).hexdigest()
        encoded=w.encode_bytes(raw);self.assertNotIn('22',encoded)
        self.assertEqual(w.decode_bytes(encoded.replace('22','***')),raw)
        self.assertEqual(w.decode_sha(w.encode_sha(digest)),digest)
        self.assertEqual(w.decode_bytes(raw.decode()),raw)
    def test_bad_encoding_fails_closed(self):
        for value in('APGZ:0','APGZ:***','APGZ:AAA'):
            with self.assertRaises(ValueError):w.decode_bytes(value)


if __name__=='__main__':unittest.main()
