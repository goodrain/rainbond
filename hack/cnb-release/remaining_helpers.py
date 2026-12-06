"""Exact source admission for the measured remaining Noble helper parents."""
import copy
import gzip
import hashlib
import json
from pathlib import Path

import noble_repair

PROFILE_PATH = Path(__file__).resolve().parent / 'reviewed-remaining-helpers.json.gz'
PROFILE_SHA256 = '84a2899c81aa22ec95a06c8fc5db35c86a9de3ad53f63bdb5714261371f2aae4'
NAMES = {'python', 'nginx', 'java-native-image'}


def load_review():
    if PROFILE_PATH.is_symlink() or not PROFILE_PATH.is_file() or PROFILE_PATH.stat().st_size > 2 * 1024**2:
        raise ValueError('remaining helper source profile must be its original regular file')
    raw = PROFILE_PATH.read_bytes()
    if hashlib.sha256(raw).hexdigest() != PROFILE_SHA256:
        raise ValueError('remaining helper source profile bytes changed')
    data = json.loads(gzip.decompress(raw))
    if (data.get('schema_version') != 1 or data.get('kind') != 'exact-reviewed-remaining-noble-helper-repair'
            or data.get('native_rebuild_and_strict_scan_required') is not True
            or data.get('actual_native_pass_claimed') is not False
            or set(data.get('images', {})) != NAMES
            or set(data.get('architectures', {})) != {'amd64', 'arm64'}):
        raise ValueError('remaining helper profile cannot broaden scope or assert native success')
    for arch, native in data['architectures'].items():
        if len(native['targets']) != 14 or {r['role'] for r in native['roles']} != {'buildpack-' + n for n in NAMES}:
            raise ValueError('remaining helper profile requires all fourteen measured native targets')
        for target in native['targets']:
            name = target['role'].removeprefix('buildpack-')
            role = next(r for r in native['roles'] if r['role'] == target['role'])
            expected = '/cnb/buildpacks/' + target['buildpack_id'].replace('/', '_') + '/' + target['buildpack_version'] + '/bin/run'
            if (target['architecture'] != arch or role['architecture'] != arch
                    or target['image'] != data['images'][name] or role['image'] != target['image']
                    or target['child'] != role['child'] or target['image_path'] != expected
                    or target.get('preserve_non_ar_modules') is not True):
                raise ValueError('remaining helper native parent, path or module-vector binding changed')
    return data


def marker(data, images):
    if not images or any(name not in data['images'] or image != data['images'][name] for name, image in images.items()):
        raise ValueError('remaining helper repair requires exact reviewed parent images')
    return {'images': images, 'profile_sha256': PROFILE_SHA256,
            'source_reviews_sha256': hashlib.sha256(noble_repair.canonical(data['source_reviews'])).hexdigest()}


def select(buildpacks):
    data = load_review()
    images = {name: image for name, image in data['images'].items()
              if isinstance(buildpacks.get(name), dict) and buildpacks[name].get('image') == image}
    return marker(data, images) if images else None


def materialize(recipe, binding):
    data = load_review()
    if not isinstance(binding, dict) or binding != marker(data, binding.get('images', {})):
        raise ValueError('remaining helper repair requires its exact reviewed source marker')
    roles = {'buildpack-' + name for name in binding['images']}
    result = copy.deepcopy(recipe)
    for kind in ('roles', 'targets'):
        result[kind] = [row for row in result[kind] if row['role'] not in roles]
        for arch in ('amd64', 'arm64'):
            result[kind].extend(copy.deepcopy([row for row in data['architectures'][arch][kind] if row['role'] in roles]))
    return result
