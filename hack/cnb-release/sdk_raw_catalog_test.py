"""Consume the existing original server catalog without rewriting its bytes."""
import base64
import copy
import json
from pathlib import Path
import tempfile
import unittest

import offline_continuation as core
import sdk_coverage_test as fixtures


class RawCatalogCompatibilityTests(unittest.TestCase):
    def fixture(self, root):
        request, source, part, current, archive, before = fixtures.CoverageTests().fixture(root)
        source_raw = core.fixed(root, request['cnb_parts']['dependencies-amd64']['source_manifest'])
        rows = json.loads(core.fixed(root, request['cnb_parts']['dependencies-amd64']['resource_proof']))['resources']
        objects = []
        for resource, artifact in zip(rows, part['artifacts']):
            url = source['dependency_mirror'] + '/' + resource['path']
            objects.append({'artifact': copy.deepcopy(artifact), 'sha256': resource['sha256'],
                            'bytes': resource['bytes'], 'url': url,
                            'verification': {'ok': True, 'sha256': resource['sha256'],
                                'size': resource['bytes'], 'url': url,
                                'authenticated_whole_object_verified': True,
                                'public_whole_object_verified': True}})
        raw = {'schema_version': 1, 'purpose': 'verified_raw_resource_catalog',
               'base_manifest_sha256': part['base_manifest_sha256'],
               'base_manifest_payload': base64.b64encode(source_raw).decode(),
               'release': source['release'], 'snapshot': source['snapshot'],
               'architecture': 'amd64', 'context': 'public-test-context',
               'objects': objects, 'complete': True, 'ready': False}
        return source, part, current, raw, archive, before

    def test_actual_original_objects_shape_covers_subset_and_preserves_raw_and_whole_package(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as temporary:
            source, part, current, receipt, archive, original = self.fixture(Path(temporary))
            saved = core.canonical(receipt)
            result = core.sdk_coverage(source, part, current, 'amd64', receipt)
            self.assertTrue(result['complete'])
            self.assertEqual(result['covered_artifact_count'], 1)
            self.assertEqual(result['archive_extra_artifact_count'], 2)
            self.assertEqual(core.canonical(receipt), saved)
            self.assertEqual(archive.read_bytes(), original)

    def test_inactive_object_corruption_failed_readback_or_wrong_source_is_not_missing_coverage(self):
        for case in ('readback', 'bytes', 'uri', 'source', 'architecture', 'inventory'):
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as temporary:
                source, part, current, receipt, archive, before = self.fixture(Path(temporary))
                if case == 'readback': receipt['objects'][0]['verification']['public_whole_object_verified'] = False
                elif case == 'bytes': receipt['objects'][0]['bytes'] += 1
                elif case == 'uri': receipt['objects'][0]['artifact']['uri'] += '.changed'
                elif case == 'source': receipt['base_manifest_payload'] = base64.b64encode(core.canonical(current)).decode()
                elif case == 'architecture': receipt['architecture'] = 'arm64'
                else: receipt['objects'].pop()
                with self.assertRaises(ValueError):
                    core.sdk_coverage(source, part, current, 'amd64', receipt)
                self.assertEqual(archive.read_bytes(), before)
