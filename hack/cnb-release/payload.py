#!/usr/bin/env python3
"""Carry small release records through job outputs, without artifact storage."""
import argparse
import base64
import gzip
import json
import os
from pathlib import Path

LIMIT = 4 * 1024 * 1024


def encode(data):
    if len(data) > LIMIT:
        raise ValueError('release metadata exceeds 4 MiB')
    json.loads(data)
    payload = base64.b64encode(gzip.compress(data, mtime=0)).decode()
    if len(payload) > 512 * 1024:
        raise ValueError('compressed job output exceeds 512 KiB')
    return payload


def decode(value):
    import io
    compressed = base64.b64decode(value, validate=True)
    if len(compressed) > 512 * 1024:
        raise ValueError('release payload too large')
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError('release metadata exceeds 4 MiB')
    json.loads(data)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['emit', 'restore'])
    parser.add_argument('--file', required=True)
    parser.add_argument('--name', default='payload')
    parser.add_argument('--log-lock', action='store_true')
    args = parser.parse_args()
    if args.command == 'restore':
        data = decode(os.environ['CNB_PAYLOAD'])
        path = Path(args.file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    else:
        value = encode(Path(args.file).read_bytes())
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write(args.name + '=' + value + '\n')
        if args.log_lock:
            print('CNB-LOCK-PAYLOAD: ' + value)


if __name__ == '__main__':
    main()
