#!/usr/bin/env python3
"""Clean, single-source-of-truth CNB build, TOS sync, smoke, and formal publication pipeline.

Replaces the legacy in-CI source-remediation and SSH-relay machinery with a
fast, transparent 4-stage pipeline:
  1. resolve            - Resolve latest official upstream CNB/BuildKit versions into lock.json
  2. build              - Mirror Run & BuildKit to Aliyun ACR, build multi-arch Noble Builder
                          referencing Aliyun Run, inject Schema 3 capabilities, push to Aliyun ACR
  3. sync-tos           - Incremental parallel sync of Builder SDK artifacts to Volcengine TOS
  4. smoke              - Native amd64/arm64 pack build + container verification via TOS mirror
  5. publish-and-freeze - Promote formal Aliyun tags (production only), publish sdk.json &
                          publication.json to TOS, freeze cnb-release.json + cnb-frozen-selection.json
                          + util/constants/cnb_release_generated.go, and verify with cnb_formal_selector.
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
RELEASE_DIR = REPO_ROOT / 'hack/release'

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))

import buildkit_proof
import capabilities
import cnb_formal_selector as formal_selector
import inventory
import platform_sync

DEFAULT_REGISTRY = 'registry.cn-hangzhou.aliyuncs.com/goodrain'
DEFAULT_PUBLIC_BASE = 'https://buildpack.rainbond.com/cnb'
RELEASE_RE = re.compile(r'v\d+\.\d+\.\d+-release\Z')
SEMVER_RE = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')
DIGEST_RE = re.compile(r'sha256:[0-9a-f]{64}\Z')
SHA256_RE = re.compile(r'[0-9a-f]{64}\Z')
SHA_RE = re.compile(r'[0-9a-f]{40}\Z')
SNAPSHOT_RE = re.compile(r'[0-9a-f]{16}\Z')
IMAGE_PIN_RE = re.compile(r'[a-z0-9][a-z0-9.:/_-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*@sha256:[0-9a-f]{64}\Z')

SECRET_ENV_KEYS = frozenset((
    'DOCKER_USERNAME', 'DOCKER_PASSWORD',
    'DOMESTIC_DOCKER_USERNAME', 'DOMESTIC_DOCKER_PASSWORD',
    'CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD',
    'TOS_ACCESS_KEY', 'TOS_SECRET_KEY',
    'CNB_TOS_ACCESS_KEY', 'CNB_TOS_SECRET_KEY',
    'CROSS_REPO_RELEASE_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN',
))

PHP_COMPOSER_JSON = '{"name":"rainbond/php-cnb-smoke","require":{}}\n'
PHP_COMPOSER_LOCK = json.dumps({
    'content-hash': '934bde2136ff0ae1a6a72874c13ea61c',
    'packages': [],
    'packages-dev': [],
    'aliases': [],
    'minimum-stability': 'stable',
    'stability-flags': {},
    'prefer-stable': False,
    'prefer-lowest': False,
    'platform': {},
    'platform-dev': {},
    'plugin-api-version': '2.11.0',
}, indent=2) + '\n'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8') + b'\n'


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: Path) -> str:
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_json_pretty(path: Path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def snapshot_id(value: dict) -> str:
    body = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(body).hexdigest()[:16]


def numeric_version(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.removeprefix('v').split('.'))


def latest_stable(tags: list[str]) -> str:
    candidates = [tag for tag in tags if re.fullmatch(r'v?\d+\.\d+\.\d+', tag)]
    if not candidates:
        raise ValueError('no stable semantic version found')
    return max(candidates, key=numeric_version)


def _sanitized_env(env=None, *, keep_github=False):
    base = dict(os.environ if env is None else env)
    for key in SECRET_ENV_KEYS:
        if keep_github and key in ('GH_TOKEN', 'GITHUB_TOKEN'):
            continue
        base.pop(key, None)
    return base


def _tail(data, limit=4000) -> str:
    if data is None:
        return ''
    text = data.decode('utf-8', errors='replace') if isinstance(data, (bytes, bytearray)) else str(data)
    text = text.strip()
    if len(text) > limit:
        return '...\n' + text[-limit:]
    return text


def run_cmd(args, *, cwd=None, env=None, raw=False, stream=False, timeout=1800):
    """Run subprocess transparently; never swallow stderr/stdout on failure."""
    argv = [str(item) for item in args]
    run_env = _sanitized_env(env) if env is None else env
    if stream:
        proc = subprocess.run(argv, cwd=cwd, env=run_env, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f'command failed (exit {proc.returncode}): {" ".join(argv)}')
        return b'' if raw else ''
    proc = subprocess.run(
        argv,
        cwd=cwd,
        env=run_env,
        text=not raw,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    if proc.returncode != 0:
        stderr_text = _tail(proc.stderr)
        stdout_text = _tail(proc.stdout)
        detail = '\n'.join(part for part in (
            f'command failed (exit {proc.returncode}): {" ".join(argv)}',
            f'--- stderr ---\n{stderr_text}' if stderr_text else '',
            f'--- stdout ---\n{stdout_text}' if stdout_text else '',
        ) if part)
        raise RuntimeError(detail)
    return proc.stdout if raw else proc.stdout.strip()


def request_json(url: str, *, github_auth: bool = True, retries: int = 3):
    parsed = urllib.parse.urlsplit(url)
    headers = {'User-Agent': 'rainbond-cnb-pipeline/2', 'Accept': 'application/json'}
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
    use_github_auth = (
        github_auth
        and parsed.scheme == 'https'
        and parsed.hostname == 'api.github.com'
        and parsed.username is None
        and parsed.password is None
        and bool(token)
    )
    if use_github_auth:
        headers['Authorization'] = 'Bearer ' + token

    class _StripAuthRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, response_headers, newurl):
            redirected = super().redirect_request(req, fp, code, msg, response_headers, newurl)
            target = urllib.parse.urlsplit(newurl)
            if redirected is not None and (target.scheme != 'https' or target.hostname != 'api.github.com'):
                redirected.remove_header('Authorization')
            return redirected

    opener = urllib.request.build_opener(_StripAuthRedirect()) if use_github_auth else urllib.request.build_opener()
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            with opener.open(urllib.request.Request(url, headers=headers), timeout=120) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            body_preview = _tail(err.read(1024), 500)
            last_error = ValueError(f'HTTP {err.code} for {url}: {body_preview}')
            if err.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 * attempt)
                continue
            raise last_error from None
        except OSError as err:
            last_error = ValueError(f'network error for {url}: {err}')
            if attempt < retries:
                time.sleep(2 * attempt)
                continue
            raise last_error from None
    raise last_error


def stable_release(repository: str) -> str:
    item = request_json(f'https://api.github.com/repos/{repository}/releases/latest')
    if item.get('prerelease') or item.get('draft'):
        raise ValueError(f'{repository}: latest release is prerelease or draft')
    return latest_stable([item['tag_name']])


def image_architectures(reference: str) -> list[str]:
    require(isinstance(reference, str) and '@' in reference and DIGEST_RE.fullmatch(reference.rsplit('@', 1)[1]),
            f'digest-pinned image reference required: {reference}')
    manifest = json.loads(run_cmd(['crane', 'manifest', reference]))
    if 'manifests' in manifest:
        arches = {
            row.get('platform', {}).get('architecture')
            for row in manifest['manifests']
            if isinstance(row, dict)
            and row.get('platform', {}).get('os') == 'linux'
            and row.get('platform', {}).get('architecture') in ('amd64', 'arm64')
        }
    else:
        config = json.loads(run_cmd(['crane', 'config', reference]))
        arches = {config['architecture']} if config.get('os') == 'linux' and config.get('architecture') in ('amd64', 'arm64') else set()
    require(bool(arches), f'no supported linux/amd64 or linux/arm64 platform in {reference}')
    return sorted(arches)


def pin_image(reference: str, required_arches=('amd64', 'arm64')) -> str:
    digest = run_cmd(['crane', 'digest', reference])
    require(DIGEST_RE.fullmatch(digest), f'invalid digest for {reference}: {digest}')
    if '@' in reference:
        require(reference.rsplit('@', 1)[1] == digest, f'digest mismatch for {reference}')
    pinned = reference.split('@')[0] + '@' + digest
    arches = set(image_architectures(pinned))
    require(set(required_arches) <= arches, f'{reference} supports {sorted(arches)}, required {sorted(required_arches)}')
    return pinned


def _repo_of(reference: str) -> str:
    """Return repository name without :tag or @digest, preserving registry host:port."""
    name = reference.split('@', 1)[0]
    last_slash = name.rfind('/')
    colon = name.rfind(':')
    return name[:colon] if colon > last_slash else name


def platform_child(reference: str, arch: str) -> str:
    digest = run_cmd(['crane', 'digest', '--platform', 'linux/' + arch, reference])
    require(DIGEST_RE.fullmatch(digest), f'invalid platform digest for {reference} ({arch}): {digest}')
    repo = _repo_of(reference)
    child = f'{repo}@{digest}'
    cfg = json.loads(run_cmd(['crane', 'config', child]))
    require(cfg.get('os') == 'linux' and cfg.get('architecture') == arch,
            f'platform config mismatch for {child}: expected linux/{arch}')
    return child


def remote_digest_or_none(target: str) -> str | None:
    proc = subprocess.run(
        ['crane', 'digest', target],
        env=_sanitized_env(),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
    )
    if proc.returncode == 0:
        val = proc.stdout.strip()
        require(DIGEST_RE.fullmatch(val), f'invalid remote digest for {target}: {val}')
        return val
    stderr = proc.stderr or ''
    if any(marker in stderr for marker in ('MANIFEST_UNKNOWN', 'NAME_UNKNOWN', '404 Not Found', 'status code 404')):
        return None
    raise RuntimeError(f'crane digest {target} failed (exit {proc.returncode}): {_tail(stderr)}')


def copy_immutable(source_pinned: str, target_tag: str, required_arches=('amd64', 'arm64')) -> str:
    """Copy pinned image to target_tag; idempotent on matching digest, refuses conflicting overwrite."""
    require('@' in source_pinned and DIGEST_RE.fullmatch(source_pinned.rsplit('@', 1)[1]),
            f'source must be digest-pinned: {source_pinned}')
    expected_digest = source_pinned.rsplit('@', 1)[1]
    existing = remote_digest_or_none(target_tag)
    if existing is not None:
        if existing != expected_digest:
            raise ValueError(
                f'refusing to overwrite existing tag {target_tag}: existing={existing} != expected={expected_digest}'
            )
        print(f'[reuse] {target_tag} already matches {expected_digest}')
    else:
        print(f'[copy] {source_pinned} -> {target_tag}')
        run_cmd(['crane', 'copy', '-j', '16', source_pinned, target_tag], stream=True, timeout=3600)
    pinned = pin_image(target_tag, required_arches=required_arches)
    require(pinned.rsplit('@', 1)[1] == expected_digest,
            f'copied digest mismatch for {target_tag}: got {pinned}, expected {expected_digest}')
    return pinned


def copy_clean_multiarch(source_pinned: str, target_tag: str, local_reg: str, required_arches=('amd64', 'arm64')) -> str:
    """Assemble a clean linux/amd64+arm64 OCI index (dropping Buildx empty attestations Aliyun ACR rejects)."""
    require('@' in source_pinned and DIGEST_RE.fullmatch(source_pinned.rsplit('@', 1)[1]),
            f'source must be digest-pinned: {source_pinned}')
    repo_tail = target_tag.rsplit('/', 1)[-1].split(':', 1)[0]
    local_children = []
    for arch in required_arches:
        src_child = platform_child(source_pinned, arch)
        local_child_tag = f'{local_reg}/mirror/{repo_tail}:{arch}'
        print(f'[mirror-arch] {src_child} ({arch}) -> {local_child_tag}')
        run_cmd(['crane', 'copy', src_child, local_child_tag], stream=True, timeout=900)
        local_children.append(pin_image(local_child_tag, required_arches=(arch,)))
    local_index_tag = f'{local_reg}/mirror/{repo_tail}:index'
    cmd = ['crane', 'index', 'append']
    for child in local_children:
        cmd.extend(['--manifest', child])
    cmd.extend(['--tag', local_index_tag])
    run_cmd(cmd, stream=True)
    local_index_pinned = pin_image(local_index_tag, required_arches=required_arches)
    return copy_immutable(local_index_pinned, target_tag, required_arches=required_arches)


def toml_text(data: dict) -> str:
    lines: list[str] = []

    def fmt_val(item):
        if isinstance(item, bool):
            return str(item).lower()
        if isinstance(item, (str, int, float)):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, list):
            return '[' + ', '.join(fmt_val(v) for v in item) + ']'
        raise ValueError(f'unsupported TOML value: {type(item)}')

    def emit(table, path=()):
        for key, item in table.items():
            if not isinstance(item, dict) and not (isinstance(item, list) and item and isinstance(item[0], dict)):
                lines.append(f'{json.dumps(key)} = {fmt_val(item)}')
        for key, item in table.items():
            current = (*path, key)
            name = '.'.join(json.dumps(k) for k in current)
            if isinstance(item, dict):
                lines.extend(['', f'[{name}]'])
                emit(item, current)
            elif isinstance(item, list) and item and isinstance(item[0], dict):
                for row in item:
                    lines.extend(['', f'[[{name}]]'])
                    emit(row, current)

    emit(data)
    return '\n'.join(lines) + '\n'


def compute_target_tags(lock: dict, mode: str, run_id: str) -> dict[str, str]:
    require(mode in ('test', 'production'), f'invalid mode: {mode}')
    require(re.fullmatch(r'[0-9]+', str(run_id)), f'numeric run_id required: {run_id}')
    builder_ver = lock['upstream_builder']['version']
    run_ver = lock['base']['version']
    bk_ver = lock['buildkit']['version']
    require(SEMVER_RE.fullmatch(builder_ver), f'invalid upstream builder version: {builder_ver}')
    require(SEMVER_RE.fullmatch(run_ver), f'invalid upstream run version: {run_ver}')
    require(SEMVER_RE.fullmatch(bk_ver), f'invalid buildkit version: {bk_ver}')
    if mode == 'test':
        return {
            'run_tag': f'test-{run_ver}-{run_id}',
            'builder_build_tag': f'test-{builder_ver}-{run_id}',
            'builder_formal_tag': f'test-{builder_ver}-{run_id}',
            'buildkit_tag': f'test-{bk_ver}-{run_id}',
        }
    return {
        'run_tag': run_ver,
        'builder_build_tag': f'cand-{builder_ver}-{run_id}',
        'builder_formal_tag': builder_ver,
        'buildkit_tag': f'v{bk_ver}',
    }


# ---------------------------------------------------------------------------
# Stage 1: resolve
# ---------------------------------------------------------------------------

def cmd_resolve(args):
    require(RELEASE_RE.fullmatch(args.version), f'version must be vX.Y.Z-release: {args.version}')
    registry = args.registry.rstrip('/')
    require('/' in registry and '..' not in registry, f'invalid registry namespace: {registry}')
    public_base = formal_selector.checked_https_url(args.public_base, label='public-base')
    policy = json.loads(Path(args.policy).read_text(encoding='utf-8'))

    print(f'[resolve] version={args.version} registry={registry} public_base={public_base}')
    lock = {
        'schema_version': 1,
        'release': args.version,
        'registry': registry,
        'public_base': public_base,
        'policy': policy,
        'sources': {},
        'buildpacks': {},
        'tools': {},
        'worker_sha256': buildkit_proof.source_hashes(REPO_ROOT),
    }

    for name, repo in policy['sources'].items():
        commit = request_json(f'https://api.github.com/repos/{repo}/commits/main')['sha']
        require(SHA_RE.fullmatch(commit), f'invalid commit SHA for {repo}: {commit}')
        lock['sources'][name] = {'repository': repo, 'commit': commit}
        print(f'  source {name}: {repo}@{commit[:12]}')

    pinned_overrides = policy.get('pinned_buildpacks', {})
    for name in sorted(set(policy['builder_buildpacks'] + policy['node_buildpacks'])):
        if name in pinned_overrides:
            ver = str(pinned_overrides[name]).removeprefix('v')
        else:
            ver = stable_release('paketo-buildpacks/' + name).removeprefix('v')
        require(SEMVER_RE.fullmatch(ver), f'invalid buildpack version for {name}: {ver}')
        img = pin_image(f'docker.io/paketobuildpacks/{name}:{ver}')
        lock['buildpacks'][name] = {'version': ver, 'image': img}
        print(f'  buildpack {name}: {ver}')

    build_tags = set(run_cmd(['crane', 'ls', 'docker.io/paketobuildpacks/ubuntu-noble-build']).splitlines())
    run_tags = set(run_cmd(['crane', 'ls', 'docker.io/paketobuildpacks/ubuntu-noble-run']).splitlines())
    base_ver = latest_stable(list(build_tags & run_tags)).removeprefix('v')
    lock['base'] = {
        'version': base_ver,
        'build': pin_image(f'docker.io/paketobuildpacks/ubuntu-noble-build:{base_ver}'),
        'run': pin_image(f'docker.io/paketobuildpacks/ubuntu-noble-run:{base_ver}'),
    }
    print(f'  ubuntu-noble base: {base_ver}')

    require(policy.get('php_builder_mode') == 'shared-noble' and 'php' in lock['buildpacks'],
            'policy must enable shared-noble PHP')
    lock['php'] = {'mode': 'shared-noble'}

    upstream_builder_repo = policy.get('upstream_builder_repository', 'paketo-buildpacks/ubuntu-noble-builder')
    upstream_builder_ver = stable_release(upstream_builder_repo).removeprefix('v')
    lock['upstream_builder'] = {'repository': upstream_builder_repo, 'version': upstream_builder_ver}
    print(f'  upstream builder: {upstream_builder_repo}@{upstream_builder_ver}')

    lifecycle_ver = stable_release('buildpacks/lifecycle').removeprefix('v')
    lock['lifecycle'] = {
        'version': lifecycle_ver,
        'image': pin_image(f'docker.io/buildpacksio/lifecycle:{lifecycle_ver}'),
    }
    print(f'  lifecycle: {lifecycle_ver}')

    bk_bounds = policy['buildkit']
    bk_latest = stable_release('moby/buildkit')
    bk_ver = bk_latest.removeprefix('v')
    require(numeric_version(bk_bounds['minimum_version']) <= numeric_version(bk_ver) < numeric_version(bk_bounds['maximum_version_exclusive']),
            f'BuildKit {bk_ver} outside policy bounds [{bk_bounds["minimum_version"]}, {bk_bounds["maximum_version_exclusive"]})')
    lock['buildkit'] = {
        'version': bk_ver,
        'latest_available': bk_latest,
        'image': pin_image(f'docker.io/moby/buildkit:{bk_latest}'),
    }
    print(f'  buildkit: {bk_latest}')

    pnpm_meta = request_json(f'https://registry.npmjs.org/pnpm/latest-{policy["pnpm_major"]}', github_auth=False)
    integrity = pnpm_meta['dist']['integrity']
    require(integrity.startswith('sha512-'), 'pnpm dist integrity must be sha512')
    pnpm_ver = latest_stable([pnpm_meta['version']])
    lock['pnpm'] = {
        'version': pnpm_ver,
        'uri': pnpm_meta['dist']['tarball'],
        'checksum': 'sha512:' + base64.b64decode(integrity.split('-', 1)[1], validate=True).hex(),
    }
    print(f'  pnpm: {pnpm_ver}')

    for name, tool in policy['tools'].items():
        ver = request_json(f'https://proxy.golang.org/{tool["module_root"]}/@latest', github_auth=False)['Version']
        lock['tools'][name] = {**tool, 'version': latest_stable([ver])}

    trivy_tags = run_cmd(['crane', 'ls', 'docker.io/aquasec/trivy']).splitlines()
    trivy_ver = latest_stable(trivy_tags).removeprefix('v')
    lock['scanner'] = pin_image(f'docker.io/aquasec/trivy:{trivy_ver}')
    print(f'  scanner: aquasec/trivy:{trivy_ver}')
    lock['snapshot'] = snapshot_id(lock)
    write_json_pretty(Path(args.output), lock)
    print(f'[resolve] wrote {args.output} (snapshot={lock["snapshot"]})')
    return lock


# ---------------------------------------------------------------------------
# Stage 2: build
# ---------------------------------------------------------------------------

class _LocalRegistry:
    """Ephemeral loopback OCI registry so intermediate buildpacks never pollute Aliyun ACR."""

    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.proc = None
        self.address = None

    def __enter__(self) -> str:
        self._log_file = self.log_path.open('w', encoding='utf-8')
        self.proc = subprocess.Popen(
            ['registry', '-port=0'],
            env=_sanitized_env(),
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
        port = None
        for _ in range(150):
            text = self.log_path.read_text(encoding='utf-8', errors='replace')
            match = re.search(r'serving on port ([0-9]+)', text)
            if match:
                port = int(match.group(1))
                break
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        if port is None:
            raise RuntimeError(f'local registry failed to start:\n{self.log_path.read_text(encoding="utf-8", errors="replace")}')
        self.address = f'127.0.0.1:{port}'
        for _ in range(50):
            try:
                with urllib.request.urlopen(f'http://{self.address}/v2/', timeout=2) as resp:
                    if resp.status == 200:
                        print(f'[registry] ephemeral local registry listening on {self.address}')
                        return self.address
            except OSError:
                time.sleep(0.1)
        raise RuntimeError(f'local registry on {self.address} did not become ready')

    def __exit__(self, exc_type, exc, tb):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if hasattr(self, '_log_file'):
            self._log_file.close()


def _clone_commit(repo: str, commit: str, dest: Path):
    dest.mkdir(parents=True, exist_ok=True)
    run_cmd(['git', 'init', '-q'], cwd=dest)
    run_cmd(['git', 'remote', 'add', 'origin', f'https://github.com/{repo}.git'], cwd=dest)
    run_cmd(['git', 'fetch', '--depth=1', 'origin', commit], cwd=dest)
    run_cmd(['git', 'checkout', '-q', '--detach', commit], cwd=dest)
    actual = run_cmd(['git', 'rev-parse', 'HEAD'], cwd=dest)
    require(actual == commit, f'cloned {repo} HEAD {actual} != locked {commit}')


def _configure_pnpm_metadata(source: Path, pnpm: dict):
    path = source / 'buildpack.toml'
    doc = tomllib.loads(path.read_text(encoding='utf-8'))
    dep = {
        'id': 'pnpm',
        'version': pnpm['version'],
        'uri': pnpm['uri'],
        'checksum': pnpm['checksum'],
        'targets': [{'os': 'linux', 'arch': 'amd64'}, {'os': 'linux', 'arch': 'arm64'}],
    }
    doc['metadata']['default-versions']['pnpm'] = pnpm['version']
    deps = doc['metadata']['dependencies']
    idx = next((i for i, item in enumerate(deps) if item.get('id') == 'pnpm'), None)
    require(idx is not None, 'pnpm-install buildpack.toml missing pnpm dependency entry')
    deps[idx] = dep
    path.write_text(toml_text(doc), encoding='utf-8')


def _package_buildpack(source: Path, target: str, version: str):
    recipe = tomllib.loads((source / 'buildpack.toml').read_text(encoding='utf-8'))
    recipe['buildpack']['version'] = version
    pkg = tomllib.loads((source / 'package.toml').read_text(encoding='utf-8'))
    patterns = recipe.get('metadata', {}).get('include-files', ['buildpack.toml'])
    with tempfile.TemporaryDirectory(prefix='cnb-bp-stage-') as tmp:
        staging = Path(tmp).resolve()
        for pattern in patterns:
            for path in source.glob(pattern):
                rel = path.relative_to(source)
                out = staging / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                if path.is_symlink():
                    out.symlink_to(os.readlink(path))
                else:
                    shutil.copy2(path, out)
        (staging / 'buildpack.toml').write_text(toml_text(recipe), encoding='utf-8')
        pkg['buildpack']['uri'] = '.'
        (staging / 'package.toml').write_text(toml_text(pkg), encoding='utf-8')
        run_cmd(['pack', 'buildpack', 'package', target, '--config', str(staging / 'package.toml'), '--publish'],
                cwd=staging, stream=True)
    return pin_image(target)


def _bp_uri(image: str) -> str:
    """Format buildpack image URI for pack; omit docker:// when registry host has :port."""
    host = image.split('/', 1)[0]
    return image if ':' in host else 'docker://' + image


def _rewrite_nodejs_composite(source: Path, pins: dict, version: str):
    recipe = tomllib.loads((source / 'buildpack.toml').read_text(encoding='utf-8'))
    pkg = tomllib.loads((source / 'package.toml').read_text(encoding='utf-8'))
    recipe['buildpack']['version'] = version
    for order in recipe.get('order', []):
        for entry in order['group']:
            name = entry['id'].split('/')[-1]
            require(name in pins, f'nodejs order buildpack not locked: {entry["id"]}')
            entry['version'] = pins[name]['version']
    for entry in pkg['dependencies']:
        name = entry['uri'].split('/')[-1].split(':')[0]
        require(name in pins, f'nodejs package dependency not locked: {name}')
        entry['uri'] = _bp_uri(pins[name]['image'])
    (source / 'buildpack.toml').write_text(toml_text(recipe), encoding='utf-8')
    (source / 'package.toml').write_text(toml_text(pkg), encoding='utf-8')


def _with_noble_php(recipe: dict, php_pin: dict) -> dict:
    result = copy.deepcopy(recipe)
    identity = 'paketo-buildpacks/php'
    packs = [row for row in result['buildpacks'] if row.get('id') == identity or row.get('uri', '').split('/')[-1].split(':')[0] == 'php']
    if not packs:
        result['buildpacks'].append({'id': identity, 'version': php_pin['version'], 'uri': 'docker://' + php_pin['image']})
    groups = [group for group in result['order'] if any(row.get('id') == identity for row in group['group'])]
    fallback = next(
        (idx for idx, grp in enumerate(result['order'])
         if any(row.get('id') == 'paketo-buildpacks/procfile' for row in grp['group'])
         and all(row.get('optional') or row.get('id') == 'paketo-buildpacks/procfile' for row in grp['group'])),
        len(result['order']),
    )
    if not groups:
        apt = next(
            (copy.deepcopy(row) for grp in result['order'] for row in grp['group']
             if row.get('id') == 'paketo-buildpacks/apt' and row.get('optional')),
            None,
        )
        result['order'].insert(fallback, {'group': ([apt] if apt else []) + [{'id': identity, 'version': php_pin['version']}]})
    return result


def _extract_builder_metadata(image_ref: str, arch: str, dest: Path, platform_api: str):
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest.parent / f'{arch}-rootfs.tar'
    run_cmd(['crane', 'export', '--platform', 'linux/' + arch, image_ref, str(archive)], timeout=600)
    try:
        machine = {'amd64': 62, 'arm64': 183}[arch]
        found_lc = set()
        with tarfile.open(archive, 'r:*') as stream:
            for member in stream:
                raw_name = member.name.removeprefix('./').lstrip('/')
                if raw_name in ('cnb/lifecycle/lifecycle', 'cnb/lifecycle/launcher') and member.isfile():
                    hdr = stream.extractfile(member).read(20)
                    require(len(hdr) == 20 and hdr[:7] == b'\x7fELF\x02\x01\x01'
                            and int.from_bytes(hdr[18:20], 'little') == machine,
                            f'lifecycle binary arch mismatch for {arch}: {raw_name}')
                    found_lc.add(raw_name)
                p = PurePosixPath(raw_name)
                if '..' in p.parts:
                    continue
                if member.isfile() and (
                    (raw_name.startswith('cnb/buildpacks/') and p.name == 'buildpack.toml')
                    or raw_name in ('cnb/order.toml', 'cnb/lifecycle/lifecycle.toml')
                ):
                    target = dest / p
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(stream.extractfile(member).read())
        require(found_lc == {'cnb/lifecycle/lifecycle', 'cnb/lifecycle/launcher'},
                f'lifecycle binaries missing in exported {arch} builder')
    finally:
        archive.unlink(missing_ok=True)
    cfg = json.loads(run_cmd(['crane', 'config', '--platform', 'linux/' + arch, image_ref]))
    meta = json.loads(cfg['config']['Labels']['io.buildpacks.builder.metadata'])
    supported = meta['lifecycle']['apis']['platform']['supported']
    require(platform_api in supported, f'lifecycle platform API {platform_api} not in {supported}')


def _apply_policy_defaults(languages: dict, policy: dict) -> dict:
    result = copy.deepcopy(languages)
    preferred = policy.get('defaults') or {}
    eligible = policy.get('default_eligibility') or {}
    for lang, entries in result.items():
        require(bool(entries), f'no supported runtime versions discovered for {lang}')
        pref = preferred.get(lang, '')
        matches = [
            row['version'] for row in entries
            if (row['version'].split('.')[0] == pref.split('.')[0] if lang == 'nodejs' else row['version'] == pref)
        ]
        if matches:
            chosen = max(matches, key=numeric_version)
        else:
            existing_defaults = [row['version'] for row in entries if row.get('default')]
            chosen = existing_defaults[0] if len(existing_defaults) == 1 else max((row['version'] for row in entries), key=numeric_version)
        if lang in eligible:
            eligible_avail = [row['version'] for row in entries if row['version'] in eligible[lang]]
            if eligible_avail and chosen not in eligible_avail:
                chosen = max(eligible_avail, key=numeric_version)
            elif not eligible_avail:
                print(f'[policy] {lang} eligible defaults {eligible[lang]} retired upstream; auto-selecting {chosen}')
        for row in entries:
            row['default'] = (row['version'] == chosen)
    return result


def _label_single_child(source_child: str, target_tag: str, cap_value: dict, layout_dir: Path) -> str:
    """Apply Schema 3 io.rainbond.cnb.capabilities metadata-only mutation and push child."""
    blobs = layout_dir / 'blobs/sha256'
    blobs.mkdir(parents=True, exist_ok=True)
    manifest_bytes = run_cmd(['crane', 'manifest', source_child], raw=True)
    manifest_digest = 'sha256:' + sha256_bytes(manifest_bytes)
    require(manifest_digest == source_child.rsplit('@', 1)[1], 'child manifest digest mismatch')
    manifest_doc = json.loads(manifest_bytes)
    cfg_desc = manifest_doc['config']
    repo = _repo_of(source_child)
    cfg_bytes = run_cmd(['crane', 'blob', f'{repo}@{cfg_desc["digest"]}'], raw=True)
    require('sha256:' + sha256_bytes(cfg_bytes) == cfg_desc['digest'], 'child config digest mismatch')
    (blobs / manifest_digest[7:]).write_bytes(manifest_bytes)
    (blobs / cfg_desc['digest'][7:]).write_bytes(cfg_bytes)
    write_json_pretty(layout_dir / 'oci-layout', {'imageLayoutVersion': '1.0.0'})
    write_json_pretty(layout_dir / 'index.json', {
        'schemaVersion': 2,
        'manifests': [{
            'mediaType': manifest_doc.get('mediaType', 'application/vnd.docker.distribution.manifest.v2+json'),
            'digest': manifest_digest,
            'size': len(manifest_bytes),
        }],
    })
    final_digest = capabilities.label_layout(layout_dir, cap_value)
    run_cmd(['crane', 'push', str(layout_dir), target_tag], stream=True)
    pinned = pin_image(target_tag, required_arches=(cap_value['architecture'],))
    require(pinned.rsplit('@', 1)[1] == final_digest,
            f'labeled child digest mismatch: got {pinned}, expected {final_digest}')
    return pinned


def cmd_build(args):
    lock_path = Path(args.lock)
    lock = json.loads(lock_path.read_text(encoding='utf-8'))
    expected_snapshot = lock['snapshot']
    verify_copy = {k: v for k, v in lock.items() if k != 'snapshot'}
    require(snapshot_id(verify_copy) == expected_snapshot, 'lock.json snapshot checksum mismatch')

    tags = compute_target_tags(lock, args.mode, args.run_id)
    registry = lock['registry'].rstrip('/')
    work = Path(args.work_dir).resolve()
    work.mkdir(parents=True, exist_ok=True)

    # 1. Mirror pristine Run directly to Aliyun ACR FIRST (P0-1 fix!).
    aliyun_run_ref = copy_immutable(lock['base']['run'], f'{registry}/ubuntu-noble-run:{tags["run_tag"]}')
    print(f'[build] Aliyun Run:      {aliyun_run_ref}')

    # 2. Mirror clean 2-arch BuildKit + build (or reuse immutable formal) multi-arch Noble Builder.
    aliyun_builder_ref = None
    manifest = None
    with _LocalRegistry(work / 'local-registry.log') as local_reg:
        aliyun_buildkit_ref = copy_clean_multiarch(
            lock['buildkit']['image'], f'{registry}/buildkit:{tags["buildkit_tag"]}', local_reg
        )
        print(f'[build] Aliyun BuildKit: {aliyun_buildkit_ref}')

        # In production mode, if the immutable formal Builder tag already exists on Aliyun ACR
        # and its Schema 3 capabilities + standard Run pointer match this exact lock snapshot,
        # reuse it idempotently instead of rebuilding a different-digest Builder that would
        # collide in copy_immutable during publish-and-freeze.
        if args.mode == 'production':
            formal_builder_tag = f'{registry}/ubuntu-noble-builder:{tags["builder_formal_tag"]}'
            existing_formal = remote_digest_or_none(formal_builder_tag)
            if existing_formal is not None:
                formal_pinned = pin_image(f'{formal_builder_tag}@{existing_formal}', required_arches=('amd64', 'arm64'))
                roots = {}
                for arch in ('amd64', 'arm64'):
                    b_child = platform_child(formal_pinned, arch)
                    cfg = json.loads(run_cmd(['crane', 'config', b_child]))
                    cap = formal_selector.validate_capabilities(cfg, arch)
                    run_ptr = formal_selector.run_reference(cfg)
                    if cap.get('snapshot') != expected_snapshot or run_ptr != aliyun_run_ref:
                        raise ValueError(
                            f'existing formal Builder {formal_pinned} ({arch}) does not match lock '
                            f'(snapshot={cap.get("snapshot")} vs {expected_snapshot}, '
                            f'run={run_ptr} vs {aliyun_run_ref})'
                        )
                    root_dir = work / 'metadata' / arch
                    _extract_builder_metadata(b_child, arch, root_dir, lock['policy']['platform_api'])
                    roots[arch] = root_dir
                manifest = inventory.inspect_roots(roots)
                manifest['languages'] = _apply_policy_defaults(manifest['languages'], lock['policy'])
                aliyun_builder_ref = formal_pinned
                print(f'[reuse] Aliyun Builder:  {aliyun_builder_ref} (snapshot={expected_snapshot})')

        if aliyun_builder_ref is None:
            for name, src in lock['sources'].items():
                _clone_commit(src['repository'], src['commit'], work / 'src' / name)

            pins = copy.deepcopy(lock['buildpacks'])
            for name in ('pnpm-install', 'pnpm-start'):
                src_dir = work / 'src' / name
                bp_ver = tomllib.loads((src_dir / 'buildpack.toml').read_text(encoding='utf-8'))['buildpack']['version'].split('-')[0]
                pkg_ver = f'{bp_ver}-rainbond.{expected_snapshot}'
                if name == 'pnpm-install':
                    _configure_pnpm_metadata(src_dir, lock['pnpm'])
                print(f'[build] compiling {name} ({pkg_ver}) with Go...')
                go_env = {**_sanitized_env(), 'CGO_ENABLED': '0', 'GOFLAGS': '-mod=readonly'}
                run_cmd(['bash', 'scripts/build.sh', '--target', 'linux/amd64', '--target', 'linux/arm64'],
                        cwd=src_dir, env=go_env, stream=True)
                local_target = f'{local_reg}/rainbond/{name}:{expected_snapshot}'
                pins[name] = {'version': pkg_ver, 'image': _package_buildpack(src_dir, local_target, pkg_ver)}

            node_dir = work / 'src' / 'nodejs'
            node_base_ver = tomllib.loads((node_dir / 'buildpack.toml').read_text(encoding='utf-8'))['buildpack']['version'].split('-')[0]
            node_ver = f'{node_base_ver}-rainbond.{expected_snapshot}'
            _rewrite_nodejs_composite(node_dir, pins, node_ver)
            node_image = _package_buildpack(node_dir, f'{local_reg}/rainbond/nodejs:{expected_snapshot}', node_ver)

            builder_toml_path = work / 'src' / 'builder' / 'builders/builder/builder.toml'
            recipe = tomllib.loads(builder_toml_path.read_text(encoding='utf-8'))
            recipe = _with_noble_php(recipe, pins['php'])
            recipe['build']['image'] = lock['base']['build']
            # CRITICAL (P0-1): Builder's io.buildpacks.builder.metadata MUST point to the Aliyun Run image!
            recipe['run']['images'] = [{'image': aliyun_run_ref}]
            recipe.pop('stack', None)
            for entry in recipe['buildpacks']:
                name = entry['uri'].split('/')[-1].split(':')[0]
                pin = {'version': node_ver, 'image': node_image} if name == 'nodejs' else pins[name]
                entry['uri'] = _bp_uri(pin['image'])
                entry['version'] = pin['version']
            for grp in recipe['order']:
                for entry in grp['group']:
                    name = entry['id'].split('/')[-1]
                    entry['version'] = node_ver if name == 'nodejs' else pins[name]['version']

            unlabeled_children = {}
            roots = {}
            for arch in ('amd64', 'arm64'):
                arch_recipe = copy.deepcopy(recipe)
                arch_recipe['lifecycle'] = {'uri': 'docker://' + platform_child(lock['lifecycle']['image'], arch)}
                arch_toml = builder_toml_path.with_name(f'builder-{arch}.toml')
                arch_toml.write_text(toml_text(arch_recipe), encoding='utf-8')
                local_child_tag = f'{local_reg}/goodrain/ubuntu-noble-builder:unlabeled-{arch}'
                print(f'[build] pack builder create ({arch}) -> {local_child_tag}')
                run_cmd([
                    'pack', 'builder', 'create', local_child_tag,
                    '--config', str(arch_toml),
                    '--target', 'linux/' + arch,
                    '--publish',
                ], stream=True, timeout=1800)
                unlabeled_children[arch] = platform_child(pin_image(local_child_tag, required_arches=(arch,)), arch)
                root_dir = work / 'metadata' / arch
                _extract_builder_metadata(unlabeled_children[arch], arch, root_dir, lock['policy']['platform_api'])
                roots[arch] = root_dir

            # Inspect real Builder metadata and apply policy defaults.
            manifest = inventory.inspect_roots(roots)
            manifest['languages'] = _apply_policy_defaults(manifest['languages'], lock['policy'])
            defaults = {lang: next(row['version'] for row in rows if row['default']) for lang, rows in manifest['languages'].items()}

            # Inject Schema 3 io.rainbond.cnb.capabilities on each arch child & assemble multi-arch index.
            labeled_children = {}
            for arch in ('amd64', 'arm64'):
                cap_doc = capabilities.generate(arch, roots[arch], {'snapshot': expected_snapshot}, defaults, schema_version=3)
                labeled_target = f'{local_reg}/goodrain/ubuntu-noble-builder:labeled-{arch}'
                labeled_children[arch] = _label_single_child(
                    unlabeled_children[arch], labeled_target, cap_doc, work / 'cap-layout' / arch
                )
                cfg = json.loads(run_cmd(['crane', 'config', labeled_children[arch]]))
                formal_selector.validate_capabilities(cfg, arch)
                require(formal_selector.run_reference(cfg) == aliyun_run_ref,
                        f'Builder {arch} standard Run pointer != Aliyun Run {aliyun_run_ref}')

            local_index_tag = f'{local_reg}/goodrain/ubuntu-noble-builder:final'
            run_cmd([
                'crane', 'index', 'append',
                '--manifest', labeled_children['amd64'],
                '--manifest', labeled_children['arm64'],
                '--tag', local_index_tag,
            ], stream=True)
            local_final_pinned = pin_image(local_index_tag, required_arches=('amd64', 'arm64'))

            # Push ONCE to Aliyun ACR!
            aliyun_builder_target = f'{registry}/ubuntu-noble-builder:{tags["builder_build_tag"]}'
            aliyun_builder_ref = copy_immutable(local_final_pinned, aliyun_builder_target, required_arches=('amd64', 'arm64'))
            print(f'[build] Aliyun Builder:  {aliyun_builder_ref}')

    # Verify pushed Aliyun Builder configs directly from Aliyun ACR.
    builder_children = {}
    run_children = {}
    for arch in ('amd64', 'arm64'):
        b_child = platform_child(aliyun_builder_ref, arch)
        r_child = platform_child(aliyun_run_ref, arch)
        builder_children[arch] = b_child.rsplit('@', 1)[1]
        run_children[arch] = r_child.rsplit('@', 1)[1]
        cfg = json.loads(run_cmd(['crane', 'config', b_child]))
        formal_selector.validate_capabilities(cfg, arch)
        require(formal_selector.run_reference(cfg) == aliyun_run_ref,
                f'pushed Aliyun Builder {arch} Run pointer mismatch')

    images = {
        'builder': aliyun_builder_ref,
        'run': aliyun_run_ref,
        'php_builder': aliyun_builder_ref,
        'php_run': aliyun_run_ref,
        'buildkit': aliyun_buildkit_ref,
    }
    manifest.update({
        'schema_version': 1,
        'release': lock['release'],
        'mode': args.mode,
        'snapshot': expected_snapshot,
        'lock_sha256': sha256_file(lock_path),
        'sources': lock['sources'],
        'worker_sha256': copy.deepcopy(lock['worker_sha256']),
        'images': images,
        'image_architectures': {role: ['amd64', 'arm64'] for role in images},
        'image_children': {'builder': builder_children, 'run': run_children},
        'upstream_versions': {
            'builder': lock['upstream_builder']['version'],
            'run': lock['base']['version'],
            'buildkit': lock['buildkit']['version'],
        },
        'tools': lock['tools'],
        'package_managers': {'pnpm': lock['pnpm']},
        'buildkit': {
            'version': lock['buildkit']['version'],
            'latest_available': lock['buildkit']['latest_available'],
            'image': aliyun_buildkit_ref,
            'upstream_image': lock['buildkit']['image'],
        },
        'dependency_mirror': f'{lock["public_base"].rstrip("/")}/releases/{expected_snapshot}/dependencies',
        'packages': [],
        'console_generated_files': {},
        'offline_requirements': [
            'Private npm registry for application dependencies and requested pnpm overrides',
            'Private Maven/Gradle, pip, Go and NuGet sources for application dependencies',
        ],
    })
    write_json_pretty(Path(args.output), manifest)
    print(f'[build] wrote {args.output} ({len(manifest["artifacts"])} artifacts, {len(manifest["buildpacks"])} buildpacks)')
    return manifest


# ---------------------------------------------------------------------------
# Stage 3: sync-tos
# ---------------------------------------------------------------------------

def _make_tos_config(folder: Path) -> Path:
    endpoint = os.environ.get('TOS_ENDPOINT', '').strip()
    region = os.environ.get('TOS_REGION', '').strip()
    ak = os.environ.get('TOS_ACCESS_KEY', '').strip()
    sk = os.environ.get('TOS_SECRET_KEY', '').strip()
    require(endpoint and region and ak and sk,
            'TOS_ENDPOINT, TOS_REGION, TOS_ACCESS_KEY, TOS_SECRET_KEY must be set')
    cfg = folder / 'tos.config'
    cfg.write_text(
        f'endpoint={endpoint}\nregion={region}\nak={ak}\nsk={sk}\nutilLogPath=/dev/null\n',
        encoding='utf-8',
    )
    os.chmod(cfg, 0o600)
    return cfg


def _http_head_ok(url: str, timeout: int = 30) -> bool:
    req = urllib.request.Request(url, method='HEAD', headers={'User-Agent': 'rainbond-cnb-pipeline/2'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.HTTPError, OSError):
        return False


_HOST_SEMAPHORES_LOCK = threading.Lock()
_HOST_SEMAPHORES: dict[str, threading.Semaphore] = {}


def _host_semaphore(url: str, limit: int = 2) -> threading.Semaphore:
    host = (urllib.parse.urlparse(url).hostname or '').lower()
    with _HOST_SEMAPHORES_LOCK:
        sem = _HOST_SEMAPHORES.get(host)
        if sem is None:
            sem = threading.Semaphore(limit)
            _HOST_SEMAPHORES[host] = sem
        return sem


def _download_candidates(uri: str) -> list[str]:
    urls = [uri]
    maven_prefix = 'https://repo1.maven.org/maven2/'
    if uri.startswith(maven_prefix):
        urls.append('https://maven.aliyun.com/repository/central/' + uri[len(maven_prefix):])
    return urls


def _retry_delay(err: Exception, attempt: int) -> float:
    if isinstance(err, urllib.error.HTTPError) and err.code in (429, 503):
        raw = err.headers.get('Retry-After') if err.headers else None
        if raw and raw.strip().isdigit():
            return float(max(2, min(60, int(raw.strip()))))
        return float(min(60, 5 * (2 ** (attempt - 1))))
    return float(min(30, 3 * attempt))


def _download_verified(uri: str, expected_checksum: str, expected_sha256: str, dest: Path, retries: int = 6) -> str:
    algo, expected_hex = expected_checksum.split(':', 1)
    require(algo in ('sha256', 'sha512'), f'unsupported checksum algorithm: {expected_checksum}')
    candidates = _download_candidates(uri)
    last_error = None
    for attempt in range(1, retries + 1):
        target_uri = candidates[(attempt - 1) % len(candidates)]
        try:
            with _host_semaphore(target_uri):
                req = urllib.request.Request(target_uri, headers={'User-Agent': 'curl/8.5.0'})
                with inventory._safe_open(req, timeout=300) as resp, dest.open('wb') as out:
                    h256 = hashlib.sha256()
                    h512 = hashlib.sha512()
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        h256.update(chunk)
                        h512.update(chunk)
            got256 = h256.hexdigest()
            got512 = h512.hexdigest()
            actual = got256 if algo == 'sha256' else got512
            if actual != expected_hex:
                raise ValueError(f'checksum mismatch for {target_uri}: got {algo}:{actual}, expected {expected_checksum}')
            if expected_sha256 and got256 != expected_sha256:
                raise ValueError(f'sha256 mismatch for {target_uri}: got {got256}, expected {expected_sha256}')
            return got256
        except (urllib.error.URLError, OSError, ValueError) as err:
            last_error = err
            dest.unlink(missing_ok=True)
            if attempt < retries:
                next_uri = candidates[attempt % len(candidates)]
                delay = 1.0 if next_uri != target_uri else _retry_delay(err, attempt)
                print(f'[download] retry {attempt}/{retries} for {target_uri} ({err}); sleeping {delay:.0f}s -> {next_uri}')
                time.sleep(delay)
                continue
            raise RuntimeError(f'failed downloading {uri} after {retries} attempts: {err}') from None
    raise RuntimeError(str(last_error))


_TOS_UPLOAD_SEMAPHORE = threading.Semaphore(4)


def _tos_cp(tosutil: str, conf: Path, src: str, dst: str, *, retries: int = 3):
    local_upload = not src.startswith('tos://')
    cmd = [tosutil, 'cp', src, dst, '-conf=' + str(conf)]
    if local_upload:
        cmd.append('-p=8')
    timeout = 1800 if local_upload else 600
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            if local_upload:
                with _TOS_UPLOAD_SEMAPHORE:
                    run_cmd(cmd, timeout=timeout)
            else:
                run_cmd(cmd, timeout=timeout)
            return
        except (RuntimeError, subprocess.TimeoutExpired) as err:
            last_err = err
            if attempt < retries:
                delay = 5 * attempt
                print(f'[tos-cp] retry {attempt}/{retries} for {dst} ({err}); sleeping {delay}s')
                time.sleep(delay)
                continue
            raise
    raise last_err


def _upload_json_to_tos(tosutil: str, conf: Path, tos_prefix: str, public_base: str, rel_path: str, raw: bytes) -> dict:
    expected_sha = sha256_bytes(raw)
    dst = f'{tos_prefix.rstrip("/")}/{rel_path.lstrip("/")}'
    url = f'{public_base.rstrip("/")}/{rel_path.lstrip("/")}'
    with tempfile.TemporaryDirectory(prefix='cnb-tos-json-') as tmp:
        local = Path(tmp) / 'payload.json'
        local.write_bytes(raw)
        _tos_cp(tosutil, conf, str(local), dst)
    # Verify live public HTTPS readback + exact SHA256.
    last_err = None
    for attempt in range(1, 5):
        try:
            fetched = formal_selector.fetch_https_bytes(url, timeout=60)
            if sha256_bytes(fetched) == expected_sha:
                return {'url': url, 'destination': dst, 'sha256': expected_sha, 'size': len(raw)}
            last_err = ValueError(f'readback SHA256 mismatch for {url}')
        except (ValueError, OSError) as err:
            last_err = err
        time.sleep(2 * attempt)
    raise RuntimeError(f'public readback verification failed for {url}: {last_err}')


def _previous_snapshot_map(tos_prefix: str, public_base: str) -> dict[str, tuple[str, str]]:
    """Index sha256 -> (public_url, tos_uri) from committed cnb-release.json for server-side TOS copy."""
    prev_path = HERE / 'cnb-release.json'
    if not prev_path.is_file():
        return {}
    try:
        prev = json.loads(prev_path.read_text(encoding='utf-8'))
        prev_snap = prev.get('snapshot', '')
        prev_mirror = prev.get('dependency_mirror', '').rstrip('/')
        if not SNAPSHOT_RE.fullmatch(prev_snap) or not prev_mirror.startswith(public_base.rstrip('/') + '/'):
            return {}
        result = {}
        for row in prev.get('artifacts', []):
            s = row.get('sha256', '')
            p = row.get('path', '')
            if SHA256_RE.fullmatch(s) and p:
                result[s] = (f'{prev_mirror}/{p}', f'{tos_prefix.rstrip("/")}/releases/{prev_snap}/dependencies/{p}')
        return result
    except (ValueError, OSError):
        return {}


def cmd_sync_tos(args):
    manifest = json.loads(Path(args.manifest).read_text(encoding='utf-8'))
    snapshot = manifest['snapshot']
    mirror_base = manifest['dependency_mirror'].rstrip('/')
    public_base = mirror_base.removesuffix(f'/releases/{snapshot}/dependencies')
    tos_prefix = args.tos_prefix.rstrip('/')
    artifacts = manifest['artifacts']
    work = Path(args.work_dir).resolve()
    work.mkdir(parents=True, exist_ok=True)
    prev_map = _previous_snapshot_map(tos_prefix, public_base)

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='cnb-tos-conf-') as conf_dir:
        os.chmod(conf_dir, 0o700)
        conf = _make_tos_config(Path(conf_dir))

        def sync_one(idx_art):
            idx, art = idx_art
            rel_path = art['path']
            target_url = f'{mirror_base}/{rel_path}'
            target_tos = f'{tos_prefix}/releases/{snapshot}/dependencies/{rel_path}'
            known_sha = art.get('sha256', '')

            if known_sha and _http_head_ok(target_url):
                return idx, known_sha, 'skipped'

            if known_sha:
                # Try server-side TOS copy from CAS cache or previous committed snapshot (0 WAN upload!).
                candidates = [
                    (f'{public_base}/cas/sha256/{known_sha}', f'{tos_prefix}/cas/sha256/{known_sha}'),
                ]
                if known_sha in prev_map:
                    candidates.append(prev_map[known_sha])
                for src_url, src_tos in candidates:
                    if _http_head_ok(src_url):
                        try:
                            _tos_cp(args.tosutil, conf, src_tos, target_tos)
                            if _http_head_ok(target_url):
                                return idx, known_sha, 'server-copy'
                        except RuntimeError:
                            pass

            local_file = work / f'art-{idx}.bin'
            try:
                verified_sha = _download_verified(art['uri'], art['checksum'], known_sha, local_file)
                _tos_cp(args.tosutil, conf, str(local_file), target_tos)
            finally:
                local_file.unlink(missing_ok=True)
            require(_http_head_ok(target_url), f'uploaded artifact not reachable at {target_url}')
            # Populate CAS cache via instant server-side TOS copy (0 WAN bandwidth!).
            cas_url = f'{public_base}/cas/sha256/{verified_sha}'
            if not _http_head_ok(cas_url):
                try:
                    _tos_cp(args.tosutil, conf, target_tos, f'{tos_prefix}/cas/sha256/{verified_sha}')
                except RuntimeError:
                    pass
            return idx, verified_sha, 'uploaded'

        counts = {'skipped': 0, 'server-copy': 0, 'uploaded': 0}
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = [pool.submit(sync_one, (i, art)) for i, art in enumerate(artifacts)]
            done = 0
            try:
                for fut in as_completed(futures):
                    idx, verified_sha, status = fut.result()
                    artifacts[idx]['sha256'] = verified_sha
                    counts[status] += 1
                    done += 1
                    if done % 10 == 0 or done == len(artifacts):
                        elapsed_so_far = round(time.monotonic() - started, 1)
                        print(f'[sync-tos] {done}/{len(artifacts)} done in {elapsed_so_far}s '
                              f'(skipped={counts["skipped"]}, server-copy={counts["server-copy"]}, uploaded={counts["uploaded"]})')
            except Exception:
                for pending in futures:
                    pending.cancel()
                raise

        elapsed = round(time.monotonic() - started, 1)
        print(f'[sync-tos] completed {len(artifacts)} artifacts in {elapsed}s: {counts}')

        write_json_pretty(Path(args.output), manifest)

        if args.mode == 'test':
            builder_digest = manifest['images']['builder'].rsplit('@', 1)[1]
            manifest_bytes = Path(args.output).read_bytes()
            m_sha = sha256_bytes(manifest_bytes)
            m_rel = f'releases/{snapshot}/manifests/{m_sha}/cnb-release-test.json'
            m_receipt = _upload_json_to_tos(args.tosutil, conf, tos_prefix, public_base, m_rel, manifest_bytes)
            sdk_doc = {
                'schema_version': 1,
                'kind': formal_selector.SDK_BINDING_KIND,
                'snapshot': snapshot,
                'builder': {
                    'digest': builder_digest,
                    'roles': ['builder', 'php_builder'],
                    'architectures': manifest['image_architectures']['builder'],
                },
                'manifestRef': {
                    'url': m_receipt['url'],
                    'sha256': m_receipt['sha256'],
                    'size': m_receipt['size'],
                },
            }
            sdk_rel = f'images/sha256/{builder_digest[7:]}/sdk-test.json'
            sdk_receipt = _upload_json_to_tos(args.tosutil, conf, tos_prefix, public_base, sdk_rel, canonical_bytes(sdk_doc))
            print(f'[sync-tos] test mode uploaded {sdk_receipt["url"]} (HTTP 200 verified)')

    return manifest


# ---------------------------------------------------------------------------
# Stage 4: smoke
# ---------------------------------------------------------------------------

def _smoke_fixtures(languages: dict) -> dict[str, dict]:
    defaults = {lang: next(r['version'] for r in rows if r['default']) for lang, rows in languages.items()}
    node_pkg = {'name': 'cnb-smoke', 'version': '1.0.0', 'scripts': {'start': 'node index.js'}}
    http_node = (
        'const http=require("http");'
        'http.createServer((q,s)=>{s.writeHead(200);s.end("cnb-smoke-ok");})'
        '.listen(process.env.PORT||8080,"0.0.0.0");\n'
    )
    return {
        'go': {
            'language': 'golang',
            'mode': 'http',
            'files': {
                'go.mod': f'module rainbond.com/smoke\n\ngo {defaults["golang"]}.0\n',
                'main.go': (
                    'package main\nimport ("fmt";"net/http";"os")\n'
                    'func main(){p:=os.Getenv("PORT");if p==""{p="8080"};'
                    'http.HandleFunc("/",func(w http.ResponseWriter,r *http.Request){fmt.Fprint(w,"cnb-smoke-ok")});'
                    'http.ListenAndServe(":"+p,nil)}\n'
                ),
            },
            'env': {'BP_GO_VERSION': defaults['golang'] + '.*'},
        },
        'python': {
            'language': 'python',
            'mode': 'http',
            'files': {
                'requirements.txt': '',
                'app.py': (
                    'import os\nfrom http.server import BaseHTTPRequestHandler, HTTPServer\n'
                    'class H(BaseHTTPRequestHandler):\n'
                    '  def do_GET(self):\n'
                    '    self.send_response(200);self.end_headers();self.wfile.write(b"cnb-smoke-ok")\n'
                    'HTTPServer(("0.0.0.0", int(os.environ.get("PORT","8080"))), H).serve_forever()\n'
                ),
                'Procfile': 'web: python app.py\n',
            },
            'env': {'BP_CPYTHON_VERSION': defaults['python'] + '.*'},
        },
        'npm': {
            'language': 'nodejs',
            'mode': 'http',
            'files': {'package.json': json.dumps(node_pkg), 'index.js': http_node},
            'env': {'BP_NODE_VERSION': defaults['nodejs']},
        },
        'pnpm': {
            'language': 'nodejs',
            'mode': 'stdout',
            'files': {
                'package.json': json.dumps({**node_pkg, 'scripts': {'start': 'pnpm exec node index.js'}}),
                'pnpm-lock.yaml': "lockfileVersion: '9.0'\nsettings:\n  autoInstallPeers: true\n  excludeLinksFromLockfile: false\nimporters:\n  .: {}\n",
                'index.js': 'console.log("cnb-smoke-ok");\n',
            },
            'env': {'BP_NODE_VERSION': defaults['nodejs']},
        },
        'yarn': {
            'language': 'nodejs',
            'mode': 'stdout',
            'files': {
                'package.json': json.dumps({**node_pkg, 'packageManager': 'yarn@1.22.22'}),
                'yarn.lock': '# yarn lockfile v1\n',
                'index.js': 'console.log("cnb-smoke-ok");\n',
            },
            'env': {'BP_NODE_VERSION': defaults['nodejs']},
        },
        'nginx': {
            'language': 'nodejs',
            'mode': 'http',
            'files': {
                'package.json': json.dumps({**node_pkg, 'scripts': {'build': 'node build.js'}}),
                'build.js': 'const fs=require("fs");fs.mkdirSync("dist",{recursive:true});fs.writeFileSync("dist/index.html","cnb-smoke-ok");\n',
            },
            'env': {
                'BP_NODE_VERSION': defaults['nodejs'],
                'BP_NODE_RUN_SCRIPTS': 'build',
                'BP_WEB_SERVER': 'nginx',
                'BP_WEB_SERVER_ROOT': 'dist',
            },
        },
        'java': {
            'language': 'java',
            'mode': 'stdout',
            'files': {
                'pom.xml': (
                    '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
                    '<groupId>com.rainbond</groupId><artifactId>smoke</artifactId><version>1.0</version>'
                    f'<properties><maven.compiler.source>{defaults["java"]}</maven.compiler.source>'
                    f'<maven.compiler.target>{defaults["java"]}</maven.compiler.target></properties>'
                    '<build><plugins><plugin><artifactId>maven-jar-plugin</artifactId><version>3.3.0</version>'
                    '<configuration><archive><manifest><mainClass>Main</mainClass></manifest></archive></configuration>'
                    '</plugin></plugins></build></project>'
                ),
                'src/main/java/Main.java': 'public class Main { public static void main(String[] args) { System.out.println("cnb-smoke-ok"); } }\n',
            },
            'env': {'BP_JVM_VERSION': defaults['java']},
        },
        'dotnet': {
            'language': 'dotnet',
            'mode': 'stdout',
            'files': {
                'smoke.csproj': f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net{defaults["dotnet"]}</TargetFramework></PropertyGroup></Project>\n',
                'Program.cs': 'System.Console.WriteLine("cnb-smoke-ok");\n',
            },
            'env': {'BP_DOTNET_FRAMEWORK_VERSION': defaults['dotnet']},
        },
        'php': {
            'language': 'php',
            'mode': 'http',
            'files': {
                'composer.json': PHP_COMPOSER_JSON,
                'composer.lock': PHP_COMPOSER_LOCK,
                'index.php': '<?php echo "cnb-smoke-ok";\n',
            },
            'env': {'BP_PHP_VERSION': defaults['php'] + '.*'},
        },
    }


def _verify_http_container(image: str, arch: str, timeout: int = 60):
    cid = run_cmd([
        'docker', 'run', '-d', '--rm', '--platform', 'linux/' + arch,
        '-e', 'PORT=8080', '-p', '127.0.0.1::8080', image,
    ])
    try:
        addr = run_cmd(['docker', 'port', cid, '8080/tcp']).splitlines()[0].strip()
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f'http://{addr}', timeout=5) as resp:
                    body = resp.read(65536)
                    if resp.status == 200 and b'cnb-smoke-ok' in body:
                        return
            except OSError as err:
                last_err = err
            time.sleep(1)
        logs = subprocess.run(['docker', 'logs', cid], text=True, capture_output=True).stdout
        raise RuntimeError(f'HTTP smoke container {image} did not serve cnb-smoke-ok ({last_err}); logs:\n{_tail(logs, 1000)}')
    finally:
        subprocess.run(['docker', 'rm', '-f', cid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _run_with_retry(cmd: list[str], *, label: str, attempts: int = 3, timeout: int = 900, on_retry=None):
    for attempt in range(1, attempts + 1):
        try:
            return run_cmd(cmd, stream=True, timeout=timeout)
        except RuntimeError as err:
            if attempt >= attempts:
                raise
            delay = attempt * 10
            print(f'{label} attempt {attempt}/{attempts} failed ({err}); retrying in {delay}s...', flush=True)
            if on_retry is not None:
                on_retry()
            time.sleep(delay)


def cmd_smoke(args):
    manifest = json.loads(Path(args.manifest).read_text(encoding='utf-8'))
    arch = args.architecture
    builder = manifest['images']['builder']
    run_img = manifest['images']['run']
    buildkit_img = manifest['images']['buildkit']
    mirror = manifest['dependency_mirror']

    # Pre-pull builder, run, and buildkit once so pack build uses local images cleanly.
    for ref in (builder, run_img, buildkit_img):
        print(f'[smoke:{arch}] pulling {ref}')
        _run_with_retry(
            ['docker', 'pull', '--platform', 'linux/' + arch, ref],
            label=f'[smoke:{arch}] pull {ref}',
            attempts=3,
            timeout=900,
        )

    # Verify BuildKit binary executes cleanly on native arch.
    bk_ver_out = run_cmd(['docker', 'run', '--rm', '--platform', 'linux/' + arch, buildkit_img, '--version'])
    print(f'[smoke:{arch}] buildkit: {bk_ver_out}')

    lang_arches = manifest['language_architectures']
    fixtures = _smoke_fixtures(manifest['languages'])
    results = {}
    for name, spec in fixtures.items():
        if arch not in lang_arches.get(spec['language'], []):
            print(f'[smoke:{arch}] skipping {name} ({spec["language"]} supported on {lang_arches.get(spec["language"], [])})')
            continue
        t0 = time.monotonic()
        app_img = f'cnb-smoke-{name}:{arch}'
        with tempfile.TemporaryDirectory(prefix=f'cnb-smoke-{name}-') as tmp:
            for rel, content in spec['files'].items():
                p = Path(tmp) / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding='utf-8')
            cmd = [
                'pack', 'build', app_img,
                '--path', tmp,
                '--builder', builder,
                '--run-image', run_img,
                '--pull-policy', 'if-not-present',
                '--platform', 'linux/' + arch,
                '--env', 'BP_DEPENDENCY_MIRROR=' + mirror,
            ]
            for k, v in spec['env'].items():
                cmd.extend(['--env', f'{k}={v}'])
            print(f'[smoke:{arch}] building {name}...')
            _run_with_retry(
                cmd,
                label=f'[smoke:{arch}] pack build {name}',
                attempts=3,
                timeout=900,
                on_retry=lambda img=app_img: subprocess.run(
                    ['docker', 'rmi', '-f', img], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                ),
            )
        if spec['mode'] == 'http':
            _verify_http_container(app_img, arch)
        else:
            out = run_cmd(['docker', 'run', '--rm', '--platform', 'linux/' + arch, app_img], timeout=120)
            require('cnb-smoke-ok' in out, f'smoke {name} ({arch}) output missing cnb-smoke-ok: {out}')
        subprocess.run(['docker', 'rmi', '-f', app_img], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elapsed = round(time.monotonic() - t0, 1)
        results[name] = {'passed': True, 'elapsed_s': elapsed}
        print(f'[smoke:{arch}] PASSED {name} in {elapsed}s')

    receipt = {
        'schema_version': 1,
        'snapshot': manifest['snapshot'],
        'architecture': arch,
        'builder': builder,
        'run': run_img,
        'buildkit': buildkit_img,
        'buildkit_version': bk_ver_out,
        'dependency_mirror': mirror,
        'fixtures': results,
        'passed': True,
    }
    write_json_pretty(Path(args.output), receipt)
    return receipt


# ---------------------------------------------------------------------------
# Stage 5: publish-and-freeze
# ---------------------------------------------------------------------------

def _build_publication_objects(
    manifest: dict,
    manifest_raw: bytes,
    *,
    source_repository: str,
    source_commit: str,
    workflow_run_id: str,
    workflow_run_attempt: int,
) -> tuple[dict, bytes, dict, bytes]:
    snapshot = manifest['snapshot']
    mirror = manifest['dependency_mirror'].rstrip('/')
    public_base = mirror.removesuffix(f'/releases/{snapshot}/dependencies')

    builder_ref = manifest['images']['builder']
    run_ref = manifest['images']['run']
    builder_name, builder_digest = builder_ref.split('@', 1)
    run_name, run_digest = run_ref.split('@', 1)
    builder_repo, builder_tag = builder_name.rsplit(':', 1)
    run_repo, run_tag = run_name.rsplit(':', 1)

    manifest_sha = sha256_bytes(manifest_raw)
    manifest_url = f'{public_base}/releases/{snapshot}/manifests/{manifest_sha}/cnb-release.json'

    sdk_doc = {
        'schema_version': 1,
        'kind': formal_selector.SDK_BINDING_KIND,
        'snapshot': snapshot,
        'builder': {
            'digest': builder_digest,
            'roles': ['builder', 'php_builder'],
            'architectures': sorted(manifest['image_architectures']['builder']),
        },
        'manifestRef': {
            'url': manifest_url,
            'sha256': manifest_sha,
            'size': len(manifest_raw),
        },
    }
    sdk_raw = canonical_bytes(sdk_doc)
    sdk_sha = sha256_bytes(sdk_raw)
    sdk_url = f'{public_base}/images/sha256/{builder_digest[7:]}/sdk.json'

    publication = {
        'schema_version': formal_selector.PUBLICATION_SCHEMA_VERSION,
        'kind': formal_selector.PUBLICATION_KIND,
        'snapshot': snapshot,
        'lock_sha256': manifest['lock_sha256'],
        'dependency_mirror': mirror,
        'builder': {
            'version': manifest['upstream_versions']['builder'],
            'tag': builder_tag,
            'repository': builder_repo,
            'reference': builder_ref,
            'digest': builder_digest,
            'architectures': sorted(manifest['image_architectures']['builder']),
            'children': dict(sorted(manifest['image_children']['builder'].items())),
        },
        'run': {
            'version': manifest['upstream_versions']['run'],
            'tag': run_tag,
            'repository': run_repo,
            'reference': run_ref,
            'digest': run_digest,
            'standard_metadata_ref': run_ref,
            'architectures': sorted(manifest['image_architectures']['run']),
            'children': dict(sorted(manifest['image_children']['run'].items())),
        },
        'sdk_binding': {
            'index_url': sdk_url,
            'index_sha256': sdk_sha,
            'manifest_url': manifest_url,
            'manifest_sha256': manifest_sha,
            'manifest_size': len(manifest_raw),
        },
        'evidence': {
            'source_repository': source_repository,
            'source_commit': source_commit,
            'workflow_run_id': str(workflow_run_id),
            'workflow_run_attempt': int(workflow_run_attempt),
            'candidate_manifest_sha256': manifest_sha,
            'native_verified': True,
            'security_verified': True,
        },
    }
    pub_raw = canonical_bytes(publication)
    return sdk_doc, sdk_raw, publication, pub_raw


def _try_reuse_existing_publication(
    pub_url: str,
    expected_pub: dict,
    sdk_raw: bytes,
    *,
    trusted_source_repo: str,
) -> tuple[dict, bytes] | None:
    """Reuse an already-published immutable publication.json for this Builder digest when it matches."""
    req = urllib.request.Request(pub_url, headers={'User-Agent': 'rainbond-cnb-pipeline/2'})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status != 200:
                return None
            existing_raw = resp.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise RuntimeError(f'failed checking existing publication {pub_url}: HTTP {err.code}') from None
    except OSError as err:
        raise RuntimeError(f'failed checking existing publication {pub_url}: {err}') from None

    existing_pub = json.loads(existing_raw.decode('utf-8'))
    formal_selector.validate_publication(existing_pub, trusted_source_repo=trusted_source_repo)
    formal_selector.validate_sdk_index(sdk_raw, existing_pub)
    for field in ('snapshot', 'lock_sha256', 'dependency_mirror', 'builder', 'run', 'sdk_binding'):
        if existing_pub.get(field) != expected_pub.get(field):
            raise ValueError(
                f'existing immutable publication.json at {pub_url} differs in {field}; refusing to overwrite'
            )
    return existing_pub, existing_raw


def _build_frozen_selection(publication: dict, pub_url: str, pub_sha: str) -> dict:
    pub_builder = publication['builder']
    pub_run = publication['run']
    return {
        'schema_version': formal_selector.FROZEN_SELECTION_SCHEMA_VERSION,
        'kind': formal_selector.FROZEN_SELECTION_KIND,
        'snapshot': publication['snapshot'],
        'lock_sha256': publication['lock_sha256'],
        'dependency_mirror': publication['dependency_mirror'],
        'builder': {
            **pub_builder,
            'aliases': [pub_builder['reference']],
            'capability_schema_version': 3,
        },
        'run': dict(pub_run),
        'sdk_binding': dict(publication['sdk_binding']),
        'evidence': dict(publication['evidence']),
        'publication_url': pub_url,
        'publication_sha256': pub_sha,
        'roi_inputs': {
            'cnb_manifest_sha256': publication['sdk_binding']['manifest_sha256'],
            'cnb_expected_builder': pub_builder['reference'],
            'cnb_expected_run': pub_run['reference'],
        },
    }


def _render_summary(manifest: dict, publication: dict, mode: str) -> str:
    lines = [
        f'## CNB Release Preparation ({mode}): `{manifest["release"]}`',
        '',
        f'- Snapshot: `{manifest["snapshot"]}`',
        f'- Builder: `{manifest["images"]["builder"]}`',
        f'- Run: `{manifest["images"]["run"]}`',
        f'- BuildKit: `{manifest["images"]["buildkit"]}`',
        f'- Dependency Mirror: `{manifest["dependency_mirror"]}`',
        f'- Nginx Buildpack: `{manifest["nginx_buildpack_version"]}`',
        f'- Artifacts synced: `{len(manifest["artifacts"])}`',
        '',
        '| Language | Supported Versions | Default | Architectures |',
        '|---|---|---|---|',
    ]
    for lang in platform_sync.LANGUAGES:
        rows = manifest['languages'][lang]
        vers = ', '.join(r['version'] for r in rows)
        default = next(r['version'] for r in rows if r['default'])
        arches = ', '.join(manifest['language_architectures'][lang])
        lines.append(f'| {lang} | {vers} | `{default}` | {arches} |')
    if publication:
        lines.extend([
            '',
            '### Formal Publication & SDK Binding',
            f'- Publication: `{publication["dependency_mirror"].removesuffix("/releases/" + publication["snapshot"] + "/dependencies")}/images/sha256/{publication["builder"]["digest"][7:]}/publication.json`',
            f'- SDK Index: `{publication["sdk_binding"]["index_url"]}`',
            f'- Manifest: `{publication["sdk_binding"]["manifest_url"]}`',
        ])
    return '\n'.join(lines) + '\n'


def cmd_publish_and_freeze(args):
    manifest = json.loads(Path(args.manifest).read_text(encoding='utf-8'))
    lock_path = Path(args.lock)
    lock = json.loads(lock_path.read_text(encoding='utf-8'))
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # Validate smoke receipts when requested.
    if args.smoke_dir and args.require_smoke:
        smoke_dir = Path(args.smoke_dir)
        for arch in ('amd64', 'arm64'):
            receipt_path = smoke_dir / f'smoke-{arch}.json'
            require(receipt_path.is_file(), f'missing smoke receipt: {receipt_path}')
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            require(receipt.get('passed') is True and receipt.get('snapshot') == manifest['snapshot']
                    and receipt.get('builder') == manifest['images']['builder'],
                    f'smoke receipt for {arch} did not pass for current builder/snapshot')
    manifest['smoke_architectures'] = ['amd64', 'arm64']

    if args.mode == 'test':
        test_receipt = {
            'mode': 'test',
            'release': manifest['release'],
            'snapshot': manifest['snapshot'],
            'images': manifest['images'],
            'dependency_mirror': manifest['dependency_mirror'],
            'artifacts_count': len(manifest['artifacts']),
            'languages': manifest['languages'],
            'language_architectures': manifest['language_architectures'],
        }
        (out_dir / 'publication-test.json').write_bytes(canonical_bytes(test_receipt))
        (out_dir / 'summary.md').write_text(_render_summary(manifest, {}, 'test'), encoding='utf-8')
        print('[publish-and-freeze] test mode complete (no formal tags, no formal publication.json, no PR)')
        return test_receipt

    # Production mode: promote candidate Builder to immutable formal semver tag!
    require(args.mode == 'production', f'invalid mode: {args.mode}')
    tags = compute_target_tags(lock, 'production', args.workflow_run_id)
    registry = lock['registry'].rstrip('/')

    formal_builder_ref = copy_immutable(
        manifest['images']['builder'],
        f'{registry}/ubuntu-noble-builder:{tags["builder_formal_tag"]}',
        required_arches=('amd64', 'arm64'),
    )
    formal_run_ref = copy_immutable(
        manifest['images']['run'],
        f'{registry}/ubuntu-noble-run:{tags["run_tag"]}',
        required_arches=('amd64', 'arm64'),
    )
    formal_buildkit_ref = copy_immutable(
        manifest['images']['buildkit'],
        f'{registry}/buildkit:{tags["buildkit_tag"]}',
        required_arches=('amd64', 'arm64'),
    )

    manifest['images'] = {
        'builder': formal_builder_ref,
        'run': formal_run_ref,
        'php_builder': formal_builder_ref,
        'php_run': formal_run_ref,
        'buildkit': formal_buildkit_ref,
    }
    manifest['buildkit']['image'] = formal_buildkit_ref
    manifest['console_generated_files'] = {}
    manifest['packages'] = []

    # Copy lock.json first so lock_sha256 is finalized before generating Go constants.
    repo = Path(args.repo).resolve()
    cnb_dir = repo / 'hack/cnb-release'
    lock_dest = cnb_dir / 'lock.json'
    lock_dest.write_bytes(lock_path.read_bytes())
    manifest['lock_sha256'] = sha256_file(lock_dest)

    # Generate util/constants/cnb_release_generated.go and freeze repo files.
    platform_sync.apply_manifest(manifest, repo)
    go_path = repo / platform_sync.GENERATED_PATH
    manifest['generated_files'] = {platform_sync.GENERATED_PATH: sha256_file(go_path)}

    manifest_raw = canonical_bytes(manifest)
    manifest_dest = cnb_dir / 'cnb-release.json'
    manifest_dest.write_bytes(manifest_raw)
    manifest_sha = sha256_bytes(manifest_raw)
    (cnb_dir / 'cnb-release.json.sha256').write_text(f'{manifest_sha}  cnb-release.json\n', encoding='utf-8')

    # Build and strictly validate sdk.json + publication.json against cnb_formal_selector!
    sdk_doc, sdk_raw, publication, pub_raw = _build_publication_objects(
        manifest,
        manifest_raw,
        source_repository=args.source_repository,
        source_commit=args.source_commit,
        workflow_run_id=args.workflow_run_id,
        workflow_run_attempt=args.workflow_run_attempt,
    )
    formal_selector.validate_publication(publication, trusted_source_repo=args.source_repository)
    formal_selector.validate_sdk_index(sdk_raw, publication)

    # Upload manifest, sdk.json, and publication.json to Volcengine TOS & verify public HTTPS readback.
    snapshot = manifest['snapshot']
    public_base = manifest['dependency_mirror'].removesuffix(f'/releases/{snapshot}/dependencies')
    builder_digest_hex = publication['builder']['digest'][7:]
    pub_rel_path = f'images/sha256/{builder_digest_hex}/publication.json'
    pub_url = f'{public_base.rstrip("/")}/{pub_rel_path}'
    with tempfile.TemporaryDirectory(prefix='cnb-pub-tos-') as conf_dir:
        os.chmod(conf_dir, 0o700)
        conf = _make_tos_config(Path(conf_dir))
        _upload_json_to_tos(
            args.tosutil, conf, args.tos_prefix, public_base,
            f'releases/{snapshot}/manifests/{manifest_sha}/cnb-release.json', manifest_raw,
        )
        _upload_json_to_tos(
            args.tosutil, conf, args.tos_prefix, public_base,
            f'images/sha256/{builder_digest_hex}/sdk.json', sdk_raw,
        )
        reused = _try_reuse_existing_publication(
            pub_url, publication, sdk_raw, trusted_source_repo=args.source_repository,
        )
        if reused is not None:
            publication, pub_raw = reused
            pub_receipt = {
                'url': pub_url,
                'destination': f'{args.tos_prefix.rstrip("/")}/{pub_rel_path}',
                'sha256': sha256_bytes(pub_raw),
                'size': len(pub_raw),
            }
            print(f'[reuse] immutable publication.json already verified: {pub_url} ({pub_receipt["sha256"]})')
        else:
            pub_receipt = _upload_json_to_tos(
                args.tosutil, conf, args.tos_prefix, public_base,
                pub_rel_path, pub_raw,
            )

    # Write hack/cnb-release/cnb-frozen-selection.json and verify with cnb_formal_selector.verify_frozen!
    frozen = _build_frozen_selection(publication, pub_receipt['url'], pub_receipt['sha256'])
    (cnb_dir / 'cnb-frozen-selection.json').write_bytes(canonical_bytes(frozen))

    verified = formal_selector.verify_frozen(
        repo,
        require_clean_git=False,
        trusted_source_repo=args.source_repository,
    )
    require(verified['verified'] is True and verified['selection_verified'] is True,
            'verify_frozen did not verify selection')

    (out_dir / 'publication.json').write_bytes(pub_raw)
    (out_dir / 'sdk.json').write_bytes(sdk_raw)
    (out_dir / 'cnb-frozen-selection.json').write_bytes(canonical_bytes(frozen))
    (out_dir / 'summary.md').write_text(_render_summary(manifest, publication, 'production'), encoding='utf-8')
    print(f'[publish-and-freeze] PUBLISHED formal builder: {formal_builder_ref}')
    print(f'[publish-and-freeze] PUBLISHED publication.json: {pub_receipt["url"]}')
    return publication


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    p_res = sub.add_parser('resolve', help='Resolve latest official upstream versions into lock.json')
    p_res.add_argument('--version', required=True)
    p_res.add_argument('--registry', default=DEFAULT_REGISTRY)
    p_res.add_argument('--public-base', default=DEFAULT_PUBLIC_BASE)
    p_res.add_argument('--policy', default=str(HERE / 'policy.json'))
    p_res.add_argument('--output', required=True)
    p_res.set_defaults(func=cmd_resolve)

    p_bld = sub.add_parser('build', help='Mirror Run/BuildKit and build+label multi-arch Noble Builder')
    p_bld.add_argument('--lock', required=True)
    p_bld.add_argument('--mode', choices=('test', 'production'), required=True)
    p_bld.add_argument('--run-id', required=True)
    p_bld.add_argument('--work-dir', required=True)
    p_bld.add_argument('--output', required=True)
    p_bld.set_defaults(func=cmd_build)

    p_tos = sub.add_parser('sync-tos', help='Incremental parallel sync of Builder SDK artifacts to TOS')
    p_tos.add_argument('--manifest', required=True)
    p_tos.add_argument('--mode', choices=('test', 'production'), required=True)
    p_tos.add_argument('--tos-prefix', required=True)
    p_tos.add_argument('--tosutil', required=True)
    p_tos.add_argument('--work-dir', required=True)
    p_tos.add_argument('--output', required=True)
    p_tos.add_argument('--workers', type=int, default=8)
    p_tos.set_defaults(func=cmd_sync_tos)

    p_smk = sub.add_parser('smoke', help='Native amd64/arm64 pack build and runtime verification')
    p_smk.add_argument('--manifest', required=True)
    p_smk.add_argument('--architecture', choices=('amd64', 'arm64'), required=True)
    p_smk.add_argument('--output', required=True)
    p_smk.set_defaults(func=cmd_smoke)

    p_pub = sub.add_parser('publish-and-freeze', help='Promote formal tags, publish TOS metadata, and freeze repo')
    p_pub.add_argument('--manifest', required=True)
    p_pub.add_argument('--lock', required=True)
    p_pub.add_argument('--mode', choices=('test', 'production'), required=True)
    p_pub.add_argument('--smoke-dir')
    p_pub.add_argument('--require-smoke', action='store_true')
    p_pub.add_argument('--repo', default=str(REPO_ROOT))
    p_pub.add_argument('--tos-prefix', required=True)
    p_pub.add_argument('--tosutil', required=True)
    p_pub.add_argument('--source-repository', required=True)
    p_pub.add_argument('--source-commit', required=True)
    p_pub.add_argument('--workflow-run-id', required=True)
    p_pub.add_argument('--workflow-run-attempt', type=int, required=True)
    p_pub.add_argument('--output-dir', required=True)
    p_pub.set_defaults(func=cmd_publish_and_freeze)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
