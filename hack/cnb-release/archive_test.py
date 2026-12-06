"""Guard fixed-digest OCI archives without rewriting Docker manifest lists."""
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import release
import oci_archive


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


# capability_id: rainbond.release.cnb-image-archive
class ImageArchiveTests(unittest.TestCase):
    def test_tagged_and_untagged_pins_preserve_source_bytes_and_import_names(self):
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
            expected_sources = set(images.values())
            calls = []
            def inspect(command, **kwargs):
                if command[:2] == ['crane', 'manifest']:
                    return blobs[command[-1].rsplit('@', 1)[1]].decode()
                if command[:2] == ['crane', 'config']:
                    selected = json.loads(blobs[command[-1].rsplit('@', 1)[1]])
                    return blobs[selected['config']['digest']].decode()
                raise AssertionError('archive metadata should be read-only')
            def pull(command, **kwargs):
                self.assertEqual(command[:5], ['crane', 'pull', '--format', 'oci', '--annotate-ref'])
                self.assertNotIn('--platform', command)
                self.assertEqual(set(command[5:-1]), expected_sources)
                calls.extend(command[5:-1])
                layout = Path(command[-1]); (layout / 'blobs/sha256').mkdir(parents=True)
                for checksum, data in blobs.items():
                    (layout / 'blobs/sha256' / checksum.split(':')[1]).write_bytes(data)
                rows = []
                for source in command[5:-1]:
                    data = blobs[source.rsplit('@', 1)[1]]
                    rows.append({'mediaType': json.loads(data)['mediaType'], 'digest': digest(data), 'size': len(data),
                                 'annotations': {'org.opencontainers.image.ref.name': source}})
                release.write_json(layout / 'index.json', {'schemaVersion': 2, 'manifests': rows})
                release.write_json(layout / 'oci-layout', {'imageLayoutVersion': '1.0.0'})
                return __import__('subprocess').CompletedProcess(command, 0, '', '')
            output = root / 'images.tar.gz'
            with patch.object(release, 'run', inspect), patch.object(oci_archive.subprocess, 'run', pull):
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
