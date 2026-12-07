#!/usr/bin/env python3
"""Fetch only a sealed local plan's missing public SDK resources into a verified CAS."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat

import inventory
import raw_plan

CHUNK = 1024**2
MAX_RESOURCE = 8 * 1024**3


def require(ok):
    if not ok: raise ValueError('missing-resource fetch or complete transfer proof rejected')


def regular(path, limit):
    path = Path(path).absolute()
    require(not any(p.is_symlink() for p in (path, *path.parents)))
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= limit)
    return path


def files(root):
    result = set()
    require(not root.is_symlink() and root.is_dir())
    for path in root.rglob('*'):
        require(not path.is_symlink())
        if path.is_dir(): continue
        regular(path, 16 * 1024**3)
        result.add(path.relative_to(root).as_posix())
    return result


class BoundedResponse:
    def __init__(self, response, work, limit, reserve):
        self.response = response; self.work = work; self.limit = limit; self.reserve = reserve; self.count = 0
        try:
            length = response.headers.get('Content-Length')
            require(length is None or (isinstance(length, str) and length.isdigit() and int(length) <= limit))
        except BaseException:
            response.close(); raise

    def __enter__(self): self.response.__enter__(); return self
    def __exit__(self, *args): return self.response.__exit__(*args)

    def read(self, size):
        require(type(size) is int and 0 < size <= CHUNK)
        count = min(size, self.limit - self.count + 1)
        require(shutil.disk_usage(self.work).free >= self.reserve + count)
        body = self.response.read(count); self.count += len(body)
        require(self.count <= self.limit)
        return body


def fetch_server_missing(manifest_path, manifest_sha256, plan_path, plan_sha256, architecture, mirrors, work_dir, *,
                         downloader=None, opener=None, max_resource_bytes=MAX_RESOURCE, reserve_bytes=1024**3):
    import server_resources
    current = raw_plan.read(manifest_path, manifest_sha256); supplied = raw_plan.read(plan_path, plan_sha256)
    raw = Path(manifest_path).read_bytes()
    selected = server_resources.validate_plan(raw, architecture, supplied, mirrors=mirrors)
    missing = [{'artifact': item, 'expected_checksums': inventory._checksums(item),
                'target_url': current['dependency_mirror'].rstrip('/') + '/' + item['path']} for item in selected]
    return _fetch_verified(current, missing, manifest_sha256, plan_sha256, work_dir,
        lambda: raw_plan.read(manifest_path, manifest_sha256) == current and raw_plan.read(plan_path, plan_sha256) == supplied,
        downloader=downloader, opener=opener, max_resource_bytes=max_resource_bytes, reserve_bytes=reserve_bytes)


def _fetch_verified(current, selected_missing, manifest_sha256, plan_sha256, work_dir, source_guard, *,
                    downloader=None, opener=None, max_resource_bytes=MAX_RESOURCE, reserve_bytes=1024**3):
    require(type(max_resource_bytes) is int and 0 < max_resource_bytes <= 16 * 1024**3
            and type(reserve_bytes) is int and reserve_bytes >= 0)
    work = Path(work_dir).absolute()
    require(not any(p.is_symlink() for p in (work, *work.parents)) and not work.exists() and work.parent.is_dir())
    require(shutil.disk_usage(work.parent).free >= reserve_bytes + CHUNK)
    work.mkdir(mode=0o700); stage = work / 'resources'; stage.mkdir(mode=0o700)
    cas = work / 'blobs/sha256'; cas.mkdir(mode=0o700, parents=True)
    run_download = downloader or inventory.download_artifacts
    open_resource = opener or inventory._safe_open
    resources = []; cas_rows = {}; allowed_cas = set()

    def bounded_open(request, timeout):
        inventory._uri(request.full_url)
        return BoundedResponse(open_resource(request, timeout=timeout), work, max_resource_bytes, reserve_bytes)

    for selected in selected_missing:
        original = copy.deepcopy(selected['artifact']); item = copy.deepcopy(original)
        require(selected['expected_checksums'] == inventory._checksums(original))
        single = copy.deepcopy(current); single['artifacts'] = [item]
        result = run_download(single, stage, opener=bounded_open)
        require(result == {'downloaded': [original['path']], 'reused': []}
                and files(stage) == {original['path']}
                and {key: value for key, value in item.items() if key != 'sha256'} ==
                    {key: value for key, value in original.items() if key != 'sha256'})
        path = regular(inventory._safe_local(stage, original['path']), max_resource_bytes)
        size = path.stat().st_size
        checksum = inventory._verify_file(path, inventory._checksums(original))
        require(isinstance(checksum, str) and raw_plan.HEX.fullmatch(checksum) and item.get('sha256') == checksum)
        # Re-read against both original upstream checksums and the computed SHA256
        # before the file is exposed in the transfer CAS.
        require(inventory._verify_file(path, inventory._checksums(item, require_complete=True)) == checksum)
        target = cas / checksum
        if target.exists():
            require(regular(target, max_resource_bytes).stat().st_size == size
                    and inventory._verify_file(target, {'sha256': checksum}) == checksum)
            path.unlink()
        else:
            require(shutil.disk_usage(work).free >= reserve_bytes)
            os.replace(path, target); target.chmod(0o400)
        cas_path = 'blobs/sha256/' + checksum; allowed_cas.add(cas_path)
        require(files(work / 'blobs') == {name.removeprefix('blobs/') for name in allowed_cas})
        row = {'artifact': original, 'upstream_uri': original['uri'], 'upstream_checksums': inventory._checksums(original),
               'sha256': checksum, 'bytes': size, 'cas_path': cas_path,
               'validation': 'whole_file_all_original_checksums_and_computed_sha256'}
        resources.append(row)
        prior = cas_rows.get(checksum)
        require(prior is None or prior['size'] == size)
        cas_rows[checksum] = {'path': cas_path, 'sha256': checksum, 'size': size}
    require(not files(stage) and len(resources) == len(selected_missing)
            and files(work / 'blobs') == {name.removeprefix('blobs/') for name in allowed_cas})
    for resource in resources:
        target = regular(work / resource['cas_path'], max_resource_bytes)
        expected_hashes = {**resource['upstream_checksums'], 'sha256': resource['sha256']}
        require(target.stat().st_size == resource['bytes']
                and inventory._verify_file(target, expected_hashes) == resource['sha256'])
    # Revalidate the sealed inputs after download; no changed source may gain a
    # complete handoff receipt even if an injected downloader returns successfully.
    require(source_guard())
    transfer = {'schema_version': 1, 'files': [cas_rows[key] for key in sorted(cas_rows)]}
    transfer_bytes = raw_plan.canonical(transfer) + b'\n'
    result = {'schema_version': 1, 'purpose': 'missing_raw_resource_handoff', 'complete': True,
              'current_manifest_sha256': manifest_sha256, 'plan_sha256': plan_sha256,
              'plan_reader_sha256': hashlib.sha256(Path(raw_plan.__file__).read_bytes()).hexdigest(),
              'inventory_sha256': hashlib.sha256(Path(inventory.__file__).read_bytes()).hexdigest(),
              'fetch_module_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'resources': resources, 'transfer_manifest': transfer,
              'transfer_manifest_sha256': hashlib.sha256(transfer_bytes).hexdigest(),
              'reuse_entries_fetched': 0, 'sdk_packages_rebuilt': False, 'ready': False}
    for name, body in [('transfer-manifest.json', transfer_bytes), ('raw-receipt.json', raw_plan.canonical(result) + b'\n')]:
        target = work / name
        with target.open('xb') as stream:
            stream.write(body); stream.flush(); os.fsync(stream.fileno())
        target.chmod(0o400)
    return result
