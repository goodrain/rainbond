#!/usr/bin/env python3
"""Fetch public OCI metadata first and only server-proven missing blobs later."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import tempfile
import time

import server_oci as oci

MAX_BLOB = 16 * 1024**3


def require(ok):
    if not ok: raise ValueError('pinned public OCI metadata or missing-blob input rejected')


def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def fresh_directory(path):
    path = oci.unlinked(path)
    require(not path.exists() and path.parent.is_dir())
    path.mkdir(mode=0o700)
    return path


def write_blob(root, digest, raw):
    require(hashlib.sha256(raw).hexdigest() == digest[7:])
    path = oci.digest_path(root, digest)
    if path.exists(): oci.check_blob(path, digest, len(raw))
    else:
        with path.open('xb') as stream: stream.write(raw)
    return path


class AnonymousCrane:
    def __init__(self, executable, auth_directory):
        self.executable = str(oci.regular(executable))
        self.root = fresh_directory(auth_directory)
        config = self.root / 'config.json'; config.write_bytes(b'{"auths":{}}\n'); config.chmod(0o600)
        self.env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'SSL_CERT_FILE', 'SSL_CERT_DIR') if key in os.environ}
        self.env.update(DOCKER_CONFIG=str(self.root), LC_ALL='C')

    def stream(self, kind, reference, output, limit, timeout=900):
        require(kind in ('manifest', 'blob') and type(limit) is int and 0 <= limit <= MAX_BLOB)
        # Official crane v0.22.1 accepts exactly one BLOB argument: repository@digest.
        process = subprocess.Popen([self.executable, kind, '--', reference], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=self.env, start_new_session=True, bufsize=0)
        selector = selectors.DefaultSelector(); selector.register(process.stdout, selectors.EVENT_READ)
        count = 0; started = time.monotonic()
        try:
            os.set_blocking(process.stdout.fileno(), False)
            while True:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0: raise TimeoutError('bounded public OCI fetch timed out')
                if not selector.select(min(remaining, .25)): continue
                body = os.read(process.stdout.fileno(), 1024 * 1024)
                if not body: break
                count += len(body); require(count <= limit); output.write(body)
            require(process.wait(timeout=5) == 0)
            return count
        finally:
            selector.close(); process.stdout.close()
            if process.poll() is None:
                try: os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError: pass
            process.wait(timeout=5)

    def __call__(self, kind, reference, limit):
        import io
        output = io.BytesIO(); self.stream(kind, reference, output, limit, timeout=120)
        return output.getvalue()


def fetch_metadata(images, architectures, destination, fetch):
    oci.inventory(images, architectures)
    root = fresh_directory(destination); (root / 'blobs/sha256').mkdir(parents=True)
    required = {}; sources = {}; documents = {}; visited = set()
    def descriptor(value, repo):
        require(isinstance(value, dict) and oci.DIGEST.fullmatch(str(value.get('digest', '')))
                and type(value.get('size')) is int and 0 <= value['size'] <= MAX_BLOB)
        digest, size = value['digest'], value['size']
        require(digest not in required or required[digest] == size)
        required[digest] = size; sources.setdefault(digest, repo + '@' + digest)
        require(len(required) <= oci.MAX_NODES and sum(required.values()) <= oci.MAX_BYTES)
        return digest
    def document(row, repo, command):
        digest = descriptor(row, repo)
        if digest not in documents:
            require(row['size'] <= oci.MAX_METADATA)
            raw = fetch(command, repo + '@' + digest, row['size'])
            require(len(raw) == row['size'] and hashlib.sha256(raw).hexdigest() == digest[7:])
            value = json.loads(raw); require(isinstance(value, dict)); write_blob(root, digest, raw)
            documents[digest] = value
        return documents[digest]
    def visit(row, repo, depth=0):
        require(depth <= 64)
        digest = descriptor(row, repo)
        if digest in visited: return
        visited.add(digest); body = document(row, repo, 'manifest'); media = row.get('mediaType')
        require(body.get('schemaVersion') == 2 and body.get('mediaType', media) == media)
        if media in oci.INDEX:
            require(isinstance(body.get('manifests'), list) and body['manifests'])
            for child in body['manifests']: visit(child, repo, depth + 1)
        elif media in oci.IMAGE:
            document(body.get('config'), repo, 'blob')
            require(isinstance(body.get('layers'), list))
            for layer in body['layers']: descriptor(layer, repo)
        elif media == oci.ARTIFACT:
            require(isinstance(body.get('blobs'), list))
            for blob in body['blobs']: descriptor(blob, repo)
        else: raise ValueError('unknown original OCI media type')
        if 'subject' in body: visit(body['subject'], repo, depth + 1)
    roots = []
    for role in sorted(images):
        reference, digest = images[role].split('@'); repo = reference.rsplit(':', 1)[0]
        raw = fetch('manifest', repo + '@' + digest, oci.MAX_METADATA)
        require(hashlib.sha256(raw).hexdigest() == digest[7:])
        body = json.loads(raw); require(isinstance(body, dict) and body.get('mediaType') in oci.INDEX | oci.IMAGE | {oci.ARTIFACT})
        row = {'digest': digest, 'size': len(raw), 'mediaType': body['mediaType']}
        write_blob(root, digest, raw); documents[digest] = body; visit(row, repo)
        row['annotations'] = {'org.opencontainers.image.ref.name': reference, 'io.containerd.image.name': reference}
        roots.append(row)
    roots.sort(key=lambda row: row['annotations']['io.containerd.image.name'])
    (root / 'oci-layout').write_bytes(b'{"imageLayoutVersion":"1.0.0"}')
    (root / 'index.json').write_bytes(canonical({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json', 'manifests': roots}))
    # The same server-side graph validator checks real config platforms, every index,
    # and attestation descriptor before a missing-data request can be accepted.
    actual = oci.plan(root, images, architectures, root.parent / '.nonexistent-cache')
    require(actual['required'] == required)
    return {'schema_version': 1, 'images': images, 'image_architectures': architectures,
            'required': actual['required'], 'metadata': sorted(documents), 'blob_sources': dict(sorted(sources.items()))}


def validate_remote_plan(remote, inventory):
    require(isinstance(remote, dict) and set(remote) == {'schema_version', 'complete', 'required', 'missing', 'available', 'images', 'image_architectures'}
            and type(remote['schema_version']) is int and remote['schema_version'] == 1
            and type(remote['complete']) is bool and remote['images'] == inventory['images']
            and remote['image_architectures'] == inventory['image_architectures']
            and remote['required'] == inventory['required'] and isinstance(remote['missing'], dict)
            and isinstance(remote['available'], dict)
            and set(remote['missing']).isdisjoint(remote['available'])
            and set(remote['missing']) | set(remote['available']) == set(inventory['required'])
            and all(inventory['required'].get(digest) == size for digest, size in remote['missing'].items())
            and all(value in ('metadata', 'cache') for value in remote['available'].values())
            and remote['complete'] == (not remote['missing']))
    return remote['missing']


def download_missing(remote, inventory, destination, fetcher, progress=None):
    missing = validate_remote_plan(remote, inventory)
    root = fresh_directory(destination); (root / 'blobs/sha256').mkdir(parents=True)
    total = sum(missing.values()); require(shutil.disk_usage(root).free >= total + 1024**3)
    files = []; count = 0
    for digest, size in sorted(missing.items()):
        target = oci.digest_path(root, digest)
        with target.open('xb') as stream:
            actual = fetcher.stream('blob', inventory['blob_sources'][digest], stream, size)
            stream.flush(); os.fsync(stream.fileno())
        oci.check_blob(target, digest, size); require(actual == size)
        files.append({'path': 'blobs/sha256/' + digest[7:], 'sha256': digest[7:], 'size': size})
        count += size
        if progress: progress({'stage': 'missing_blob_downloaded', 'sha256': digest[7:], 'bytes': size,
                               'completed_bytes': count, 'expected_bytes': total})
    return {'schema_version': 1, 'files': files}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True); parser.add_argument('--output', required=True)
    parser.add_argument('--crane', required=True); args = parser.parse_args()
    try:
        manifest = oci.json_file(args.manifest); destination = Path(args.output)
        with tempfile.TemporaryDirectory(prefix='cnb-public-crane-') as temporary:
            crane = AnonymousCrane(args.crane, Path(temporary) / 'auth')
            result = fetch_metadata(manifest['images'], manifest['image_architectures'], destination, crane)
        print(json.dumps({'stage': 'public_metadata_complete', 'required_blob_count': len(result['required']),
                          'required_blob_bytes': sum(result['required'].values()), 'metadata_blob_count': len(result['metadata'])}, sort_keys=True))
        (destination.parent / (destination.name + '.inventory.json')).write_bytes(canonical(result) + b'\n')
        return 0
    except BaseException:
        print('{"stage":"public_metadata_failed","exit_code":2}'); return 2


if __name__ == '__main__': raise SystemExit(main())
