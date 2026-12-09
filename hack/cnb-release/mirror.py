#!/usr/bin/env python3
"""Mirror every builder dependency to TOS for BP_DEPENDENCY_MIRROR.

Each artifact is downloaded from its upstream URI, verified against the
checksum in the builder metadata, uploaded to
<prefix>/releases/<snapshot>/dependencies/<url-path> and deleted locally.
Objects that already exist are skipped, so reruns only upload what is missing.
tosutil must already be configured (`tosutil config ... -conf=<file>`).
"""
import argparse
import concurrent.futures
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import inventory

HERE = Path(__file__).resolve().parent


def destination(prefix, snapshot, artifact):
    return f'{prefix.rstrip("/")}/releases/{snapshot}/dependencies/{artifact["path"]}'


def exists(tosutil, config, target):
    return subprocess.run([tosutil, 'stat', target, '-conf=' + config], capture_output=True).returncode == 0


def download(artifact, directory):
    """Download to a temporary file and verify every published checksum."""
    expected = inventory._checksums(artifact)
    digests = {algorithm: hashlib.new(algorithm) for algorithm in expected}
    request = Request(artifact['uri'], headers={'User-Agent': 'rainbond-cnb-update'})
    try:
        response = inventory._safe_open(request, timeout=120)
    except HTTPError as error:
        # Apache moves old releases to archive.apache.org; same bytes, same checksum.
        archive = inventory._apache_archive(artifact) if error.code == 404 else None
        if archive is None:
            raise
        response = inventory._safe_open(Request(archive, headers=request.headers), timeout=120)
    path = Path(tempfile.mkstemp(dir=directory)[1])
    with response, path.open('wb') as output:
        for chunk in iter(lambda: response.read(1 << 20), b''):
            output.write(chunk)
            for digest in digests.values():
                digest.update(chunk)
    if any(digests[algorithm].hexdigest() != value for algorithm, value in expected.items()):
        path.unlink()
        raise ValueError('checksum mismatch: ' + artifact['uri'])
    return path


def mirror_one(artifact, args, snapshot, directory):
    target = destination(args.prefix, snapshot, artifact)
    if exists(args.tosutil, args.tosutil_config, target):
        return 'present'
    path = download(artifact, directory)
    try:
        subprocess.run([args.tosutil, 'cp', str(path), target, '-conf=' + args.tosutil_config],
                       check=True, capture_output=True)
    finally:
        path.unlink()
    return 'uploaded'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, default=HERE / 'cnb-catalog.json')
    parser.add_argument('--prefix', required=True, help='tos://bucket/path that the public mirror URL serves')
    parser.add_argument('--tosutil', required=True)
    parser.add_argument('--tosutil-config', required=True)
    parser.add_argument('--jobs', type=int, default=4)
    args = parser.parse_args(argv)
    catalog = json.loads(args.catalog.read_text())
    if not args.prefix.startswith('tos://'):
        parser.error('--prefix must be a tos:// URL')
    counts, failures = {'present': 0, 'uploaded': 0}, []
    with tempfile.TemporaryDirectory() as directory, concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        futures = {pool.submit(mirror_one, artifact, args, catalog['snapshot'], directory): artifact
                   for artifact in catalog['artifacts']}
        for future in concurrent.futures.as_completed(futures):
            try:
                counts[future.result()] += 1
            except Exception as error:  # report every failure, then fail once
                failures.append(f'{futures[future]["path"]}: {type(error).__name__}: {error}')
    print(f'{counts["uploaded"]} uploaded, {counts["present"]} already present, {len(failures)} failed')
    for line in failures:
        print('::error::' + line)
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
