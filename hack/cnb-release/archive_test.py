"""Guard the real Skopeo source-reference contract without a registry write."""
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import release


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


# capability_id: rainbond.release.cnb-image-archive
class ImageArchiveTests(unittest.TestCase):
    def test_tag_and_digest_are_canonicalized_only_for_source_transport(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # Real OCI-shaped fixtures: one single manifest and a two-arch index.
            blobs = {}
            children = []
            for arch in ('amd64', 'arm64'):
                config = json.dumps({'os': 'linux', 'architecture': arch}, sort_keys=True).encode()
                config_digest = digest(config)
                blobs[config_digest] = config
                manifest = json.dumps({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                    'config': {'mediaType': 'application/vnd.oci.image.config.v1+json', 'digest': config_digest, 'size': len(config)},
                    'layers': []}, sort_keys=True).encode()
                manifest_digest = digest(manifest)
                blobs[manifest_digest] = manifest
                children.append({'mediaType': 'application/vnd.oci.image.manifest.v1+json', 'digest': manifest_digest,
                                 'size': len(manifest), 'platform': {'os': 'linux', 'architecture': arch}})
            index = json.dumps({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json', 'manifests': children}, sort_keys=True).encode()
            index_digest = digest(index)
            blobs[index_digest] = index
            single_digest = children[0]['digest']
            images = {
                'index': 'registry.example.com/rainbond/builder:release-1@' + index_digest,
                'single': 'registry.example.com:5000/rainbond/run:release-1@' + single_digest,
                'digest-only': 'registry.example.com/rainbond/untagged@' + single_digest,
            }
            expected_sources = {
                'docker://registry.example.com/rainbond/builder@' + index_digest,
                'docker://registry.example.com:5000/rainbond/run@' + single_digest,
                'docker://registry.example.com/rainbond/untagged@' + single_digest,
            }
            calls = []
            def skopeo(command, **kwargs):
                self.assertEqual(command[:2], ['skopeo', 'copy'])
                self.assertIn('--all', command)
                self.assertIn('--preserve-digests', command)
                source = command[-2]
                self.assertIn(source, expected_sources, 'Skopeo transport cannot accept both a tag and digest')
                calls.append(source)
                layout, original_reference = command[-1].removeprefix('oci:').split(':', 1)
                layout = Path(layout)
                (layout / 'blobs/sha256').mkdir(parents=True, exist_ok=True)
                for checksum, data in blobs.items():
                    (layout / 'blobs/sha256' / checksum.split(':')[1]).write_bytes(data)
                data = blobs[source.rsplit('@', 1)[1]]
                current = json.loads((layout / 'index.json').read_text()) if (layout / 'index.json').exists() else {'schemaVersion': 2, 'manifests': []}
                current['manifests'].append({'mediaType': json.loads(data)['mediaType'], 'digest': digest(data), 'size': len(data),
                    'annotations': {'org.opencontainers.image.ref.name': original_reference}})
                release.write_json(layout / 'index.json', current)
                return ''
            output = root / 'images.tar.gz'
            with patch.object(release, 'run', skopeo):
                release.archive_images(images, output)
            self.assertEqual(set(calls), expected_sources)
            with tarfile.open(output, 'r:gz') as archive:
                catalog = json.load(archive.extractfile('index.json'))
                original = {image.split('@')[0] for image in images.values()}
                self.assertEqual({item['annotations']['io.containerd.image.name'] for item in catalog['manifests']}, original)
                self.assertEqual({item['annotations']['org.opencontainers.image.ref.name'] for item in catalog['manifests']}, original)
                for item in catalog['manifests']:
                    data = archive.extractfile('blobs/sha256/' + item['digest'].split(':')[1]).read()
                    self.assertEqual(digest(data), item['digest'])

    def test_unpinned_archive_input_is_rejected_before_copy(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(release, 'run') as command:
            with self.assertRaises(ValueError):
                release.archive_images({'builder': 'registry.example.com/builder:mutable'}, Path(folder) / 'images.tar.gz')
            command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
