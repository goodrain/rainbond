"""Bind native BuildKit engine acceptance to fixed image and worker source bytes."""
import hashlib
from pathlib import Path
import re

WORKER_FILES = ('builder/buildkit/command.go', 'builder/build/dockerfile_build.go',
                'builder/sources/image.go', 'config/configs/rbdcomponent/chaos_config.go')
CHECKS = ('container_run', 'cgroup_wrapper', 'local_cache', 'registry_cache',
          'push', 'vm_uncompressed', 'kubernetes_pod')
ARCHITECTURES = ('amd64', 'arm64')
SHA256 = re.compile(r'[a-f0-9]{64}')
PINNED_IMAGE = re.compile(r'[^@\s]+@sha256:[a-f0-9]{64}')
UNREPAIRED_IMAGE_DIGEST = 'sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c'


def _hash_mapping(mapping):
    if (not isinstance(mapping, dict) or set(mapping) != set(WORKER_FILES)
            or any(not isinstance(value, str) or not SHA256.fullmatch(value) for value in mapping.values())):
        raise ValueError('BuildKit worker source hashes must cover the exact known files')


def source_hashes(repo):
    root = Path(repo).resolve()
    hashes = {}
    for relative in WORKER_FILES:
        path = root / relative
        if (not path.is_file() or any(entry.is_symlink() for entry in (path, *path.parents) if entry != root and root in entry.parents)
                or not (path.resolve() == root or root in path.resolve().parents)):
            raise ValueError('BuildKit worker source is missing, linked or outside the repository: ' + relative)
        with path.open('rb') as stream:
            digest = hashlib.sha256()
            for body in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(body)
            hashes[relative] = digest.hexdigest()
    return hashes


def verify_sources(mapping, repo):
    _hash_mapping(mapping)
    if mapping != source_hashes(repo):
        raise ValueError('BuildKit worker source changed after the dependency lock')
    return True


def _binding(manifest):
    if not isinstance(manifest, dict):
        raise ValueError('BuildKit acceptance requires a manifest')
    images = manifest.get('images')
    image = images.get('buildkit') if isinstance(images, dict) else None
    if not isinstance(image, str) or not PINNED_IMAGE.fullmatch(image):
        raise ValueError('BuildKit acceptance requires the exact digest-pinned image')
    if image.rsplit('@', 1)[-1] == UNREPAIRED_IMAGE_DIGEST:
        raise ValueError('the audited vulnerable BuildKit image requires its native security repair')
    buildkit = manifest.get('buildkit')
    if not isinstance(buildkit, dict) or buildkit.get('image') != image:
        raise ValueError('BuildKit acceptance metadata must match its selected image')
    kind_image = buildkit.get('kind_image')
    if not isinstance(kind_image, str) or not PINNED_IMAGE.fullmatch(kind_image):
        raise ValueError('BuildKit acceptance requires the exact digest-pinned Kind node image')
    _hash_mapping(manifest.get('worker_sha256'))
    return image, kind_image


def verify_lock(locked, manifest):
    image, kind_image = _binding(manifest)
    if not isinstance(locked, dict) or locked.get('kind_image') != kind_image:
        raise ValueError('BuildKit Kind baseline differs from the dependency lock')
    selected = manifest['buildkit']
    if selected.get('repair') != locked.get('repair'):
        raise ValueError('BuildKit repair inputs differ from the dependency lock')
    if selected.get('upstream_image') is None:
        if locked.get('repair') or locked.get('image') != image:
            raise ValueError('BuildKit locked native repair evidence is missing')
        return True
    if selected['upstream_image'] != locked.get('image'):
        raise ValueError('BuildKit upstream image differs from the dependency lock')
    records, children = selected.get('native_images'), selected.get('children')
    if not isinstance(records, dict) or set(records) != set(ARCHITECTURES) or not isinstance(children, dict) or set(children) != set(ARCHITECTURES):
        raise ValueError('BuildKit requires both native candidate image records')
    for arch in ARCHITECTURES:
        record = records[arch]
        if (not isinstance(record, dict) or record.get('architecture') != arch
                or record.get('snapshot') != manifest.get('snapshot') or record.get('upstream_image') != locked['image']
                or record.get('repair') != locked.get('repair') or not isinstance(record.get('image'), str)
                or not PINNED_IMAGE.fullmatch(record['image']) or not isinstance(children[arch], str)
                or not PINNED_IMAGE.fullmatch(children[arch])
                or record['image'].rsplit('@', 1)[-1] != children[arch].rsplit('@', 1)[-1]
                or not isinstance(record.get('evidence_sha256'), str) or not SHA256.fullmatch(record['evidence_sha256'])):
            raise ValueError('BuildKit native image provenance differs from the locked architecture')
    return True


def validate_result(manifest, proof, arch):
    image, kind_image = _binding(manifest)
    if arch not in ARCHITECTURES or not isinstance(proof, dict):
        raise ValueError('BuildKit acceptance requires a native architecture result')
    if type(proof.get('schema_version')) is not int or proof['schema_version'] != 1:
        raise ValueError('unsupported BuildKit acceptance schema')
    if proof.get('image') != image or proof.get('architecture') != arch:
        raise ValueError('BuildKit acceptance image or architecture differs from the manifest')
    if proof.get('kind_image') != kind_image:
        raise ValueError('BuildKit acceptance Kind node image differs from the locked baseline')
    _hash_mapping(proof.get('worker_sha256'))
    if proof['worker_sha256'] != manifest['worker_sha256']:
        raise ValueError('BuildKit acceptance worker source differs from the dependency lock')
    checks = proof.get('checks')
    if not isinstance(checks, dict) or set(checks) != set(CHECKS) or any(value is not True for value in checks.values()):
        raise ValueError('all BuildKit container, cache, push, VM and Kubernetes checks must pass')
    # These are observed environment records, not claims that older kernels or
    # other cgroup configurations have also been exercised.
    for field in ('kernel', 'cgroup'):
        value = proof.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError('BuildKit acceptance must record its observed kernel and cgroup')
    return True


def verify_ready(manifest):
    _binding(manifest)
    arches = manifest.get('smoke_architectures')
    if (not isinstance(arches, list) or len(arches) != 2
            or any(arch not in ARCHITECTURES for arch in arches) or set(arches) != set(ARCHITECTURES)):
        raise ValueError('both native smoke architectures must pass before readiness')
    results = manifest.get('buildkit_smoke')
    if not isinstance(results, dict) or set(results) != set(ARCHITECTURES):
        raise ValueError('both architecture-bound BuildKit acceptance results are required')
    for arch in ARCHITECTURES:
        validate_result(manifest, results[arch], arch)
    return True
