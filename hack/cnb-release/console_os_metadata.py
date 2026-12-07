#!/usr/bin/env python3
"""Prepare signed Console metadata through the existing source PR, never a build overlay."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


PREFIX = 'build/os-security/'
FILES = tuple(PREFIX + name for name in (
    'curl-package-lock.json', 'mariadb-package-lock.json',
    'package-locks/curl-InRelease', 'package-locks/mariadb-InRelease',
    'package-locks/curl-amd64-Packages.xz', 'package-locks/curl-arm64-Packages.xz',
    'package-locks/mariadb-amd64-Packages.gz', 'package-locks/mariadb-arm64-Packages.gz'))
TOOL = PREFIX + 'refresh_metadata.py'
MINIMUM_HOURS = 48
TRUST_DIR = Path(__file__).resolve().parent / 'os-metadata-trust'
DEFAULT_KEYRING = TRUST_DIR / 'debian-archive-keyring.gpg'
KEYRING_SHA256 = '506b815cbb32d9b6066b4a2aa524071e071761e7e7f68c3ac74f3061ba852017'


def ensure(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def trusted_keyring(path):
    path = Path(path)
    ensure(path.is_file() and not path.is_symlink(), 'missing or linked reviewed Debian keyring')
    ensure(digest(path.read_bytes()) == KEYRING_SHA256, 'Debian keyring differs from reviewed public material')
    source = TRUST_DIR / 'provenance.json'
    ensure(source.is_file() and not source.is_symlink(), 'missing Debian keyring source provenance')
    provenance = json.loads(source.read_text())
    ensure(provenance.get('keyring_sha256') == KEYRING_SHA256, 'Debian keyring provenance differs')
    return {'sha256': KEYRING_SHA256, 'source_provenance_sha256': digest(source.read_bytes())}


def plain_file(root, relative):
    path = root / relative
    ensure(path.is_file() and not path.is_symlink(), 'missing or linked metadata input: ' + relative)
    ensure(not any(p.is_symlink() for p in path.parents if p != root and root in p.parents),
           'linked metadata parent: ' + relative)
    return path


def inventory(root):
    directory = root / PREFIX
    ensure(directory.is_dir() and not directory.is_symlink(), 'missing Console OS metadata directory')
    result = {}
    for path in sorted(directory.rglob('*')):
        ensure(not path.is_symlink(), 'linked Console OS metadata input')
        if path.is_dir():
            continue
        relative = path.relative_to(root).as_posix()
        ensure(path.is_file(), 'nonregular Console OS metadata input')
        result[relative] = {'sha256': digest(path.read_bytes()), 'mode': path.stat().st_mode & 0o7777}
    for relative in (*FILES, TOOL, PREFIX + 'verify_packages.py'):
        plain_file(root, relative)
    return result


def source_identity(root):
    def git(*args):
        result = subprocess.run(['git', '-C', str(root), *args], text=True, capture_output=True, check=True)
        return result.stdout.strip()
    return {'commit': git('rev-parse', 'HEAD'), 'tree': git('rev-parse', 'HEAD^{tree}')}


def run_tool(root, lock_dir, keyring, *, output=None):
    command = [sys.executable, str(root / TOOL), '--lock-dir', str(lock_dir),
               '--debian-keyring', str(keyring), '--minimum-validity-hours', str(MINIMUM_HOURS),
               '--groups', 'curl', 'mariadb']
    command += ['--check-current'] if output is None else ['--output', str(output)]
    # This helper contacts only official package repositories. Do not pass release credentials or proxy settings.
    env = {name: os.environ[name] for name in ('PATH', 'TMPDIR', 'SYSTEMROOT') if name in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE='1', LC_ALL='C.UTF-8')
    result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True)
    try:
        report = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise ValueError('Console metadata tool did not return a JSON status') from None
    ensure(isinstance(report, dict), 'invalid Console metadata tool status')
    return result.returncode, report


def ready(code, report):
    return (code == 0 and report.get('status') == 'current_metadata_ready'
            and report.get('network_fetches') == 0 and report.get('package_pins_changed') is False
            and report.get('minimum_validity_hours') == MINIMUM_HOURS)


def check_current(root, keyring):
    root = Path(root).resolve()
    trust = trusted_keyring(keyring)
    before = inventory(root)
    code, report = run_tool(root, root / PREFIX, keyring)
    ensure(inventory(root) == before, 'metadata checker modified its inputs')
    ensure(trusted_keyring(keyring) == trust, 'Debian keyring changed during verification')
    ensure(ready(code, report), 'merged Console signed metadata check blocked')
    return dict(report, debian_keyring=trust)


def lock_policy(lock):
    result = {key: value for key, value in lock.items() if key not in ('metadata_sha256', 'inrelease_sha256', 'indexes')}
    indexes = lock.get('indexes')
    ensure(isinstance(indexes, dict) and set(indexes) == {'amd64', 'arm64'}, 'invalid metadata architecture set')
    result['indexes'] = {}
    for arch, index in indexes.items():
        ensure(isinstance(index, dict) and set(index) >= {'sha256', 'size'}, 'invalid metadata index')
        result['indexes'][arch] = {key: value for key, value in index.items() if key not in ('sha256', 'size')}
    return result


def validate_overlay(root, candidate):
    overlay = candidate / PREFIX
    actual = set()
    ensure(overlay.is_dir() and not overlay.is_symlink(), 'missing metadata candidate overlay')
    for path in overlay.rglob('*'):
        ensure(not path.is_symlink(), 'linked metadata candidate')
        if path.is_dir():
            continue
        ensure(path.is_file(), 'nonregular metadata candidate')
        actual.add(path.relative_to(candidate).as_posix())
    ensure(actual == set(FILES), 'candidate must contain exactly the eight metadata files')
    for group in ('curl', 'mariadb'):
        name = PREFIX + group + '-package-lock.json'
        before = json.loads(plain_file(root, name).read_text())
        after = json.loads(plain_file(candidate, name).read_text())
        ensure(set(before) == set(after) and lock_policy(before) == lock_policy(after),
               'package pin, dependency, role or repository policy changed')
    report = json.loads(plain_file(candidate, 'REFRESH_REPORT.json').read_text())
    ensure(report.get('status') == 'review_candidate_not_approved'
           and report.get('minimum_validity_hours') == MINIMUM_HOURS
           and report.get('package_pins_changed') is False
           and report.get('input_files_modified') is False, 'invalid metadata refresh policy receipt')
    groups = report.get('groups', [])
    ensure(len(groups) == 2 and {row.get('group') for row in groups} == {'curl', 'mariadb'}
           and all(row.get('pins_preserved') is True
                   and row.get('package_identity_and_dependency_changes') == [] for row in groups),
           'missing immutable package-policy results')
    changes = []
    for relative in FILES:
        old = digest(plain_file(root, relative).read_bytes())
        new = digest(plain_file(candidate, relative).read_bytes())
        if old != new:
            changes.append({'path': relative, 'before_sha256': old, 'after_sha256': new})
    ensure(sorted(report.get('changed_files', []), key=lambda row: row['path'])
           == sorted(changes, key=lambda row: row['path']), 'metadata refresh changed-file receipt differs')
    ensure(changes, 'refresh produced no metadata changes')
    return changes


def prepare(root, work_dir, keyring):
    root, work_dir = Path(root).resolve(), Path(work_dir).resolve()
    ensure(not work_dir.exists() and not work_dir.is_relative_to(root), 'work directory must be new and outside Console')
    trust = trusted_keyring(keyring)
    before = inventory(root)
    identity = source_identity(root)
    clean = subprocess.run(['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=all', '--', PREFIX],
                           text=True, capture_output=True, check=True)
    ensure(not clean.stdout.strip(), 'Console OS metadata inputs must be a clean source checkout')
    work_dir.mkdir(parents=True)
    code, check = run_tool(root, root / PREFIX, keyring)
    (work_dir / 'current-check.json').write_text(json.dumps(check, indent=2) + '\n')
    ensure(inventory(root) == before, 'metadata checker modified its inputs')
    changes = []
    status = 'current_metadata_ready'
    if not ready(code, check):
        ensure(code == 3 and check.get('status') == 'needs_metadata_refresh'
               and check.get('reason') in ('metadata_expired', 'metadata_validity_too_short'),
               'Console signed metadata check blocked; no source PR may advance')
        candidate = work_dir / 'candidate'
        code, refresh = run_tool(root, root / PREFIX, keyring, output=candidate)
        ensure(inventory(root) == before, 'metadata refresher modified its inputs')
        ensure(code == 0 and refresh.get('status') == 'review_candidate_not_approved'
               and refresh.get('package_pins_changed') is False, 'Console signed metadata refresh blocked')
        changes = validate_overlay(root, candidate)
        scratch = work_dir / 'verify-overlay'
        shutil.copytree(root / PREFIX, scratch)
        for relative in FILES:
            (scratch / relative.removeprefix(PREFIX)).write_bytes(plain_file(candidate, relative).read_bytes())
        code, verified = run_tool(root, scratch, keyring)
        (work_dir / 'candidate-check.json').write_text(json.dumps(verified, indent=2) + '\n')
        ensure(ready(code, verified), 'candidate signed metadata failed independent current check')
        ensure(inventory(root) == before, 'candidate verification modified source inputs')
        # Only authenticated metadata reaches the ordinary source PR. All diagnostics remain outside the checkout.
        originals = {row['path']: plain_file(root, row['path']).read_bytes() for row in changes}
        try:
            for relative in originals:
                plain_file(root, relative).write_bytes(plain_file(candidate, relative).read_bytes())
        except OSError:
            for relative, content in originals.items():
                (root / relative).write_bytes(content)
            raise
        status = 'metadata_review_candidate'
    after = inventory(root)
    expected = dict(before)
    for row in changes:
        expected[row['path']] = dict(before[row['path']], sha256=row['after_sha256'])
    ensure(after == expected, 'unexpected Console source mutation')
    ensure(trusted_keyring(keyring) == trust, 'Debian keyring changed during preparation')
    return {'schema_version': 1, 'status': status, 'minimum_validity_hours': MINIMUM_HOURS,
            'package_pins_changed': False, 'source': identity, 'debian_keyring': trust, 'os_security_inventory': after,
            'changed_files': changes, 'metadata_files': {name: after[name]['sha256'] for name in FILES}}


def verified_hashes(root, receipt):
    ensure(receipt.get('schema_version') == 1
           and receipt.get('status') in ('current_metadata_ready', 'metadata_review_candidate')
           and receipt.get('minimum_validity_hours') == MINIMUM_HOURS
           and receipt.get('package_pins_changed') is False, 'invalid Console metadata preparation receipt')
    ensure(receipt.get('debian_keyring') == trusted_keyring(DEFAULT_KEYRING), 'Console metadata keyring binding changed')
    root = Path(root).resolve()
    ensure(receipt.get('source') == source_identity(root), 'Console metadata source identity changed')
    current = inventory(root)
    ensure(receipt.get('os_security_inventory') == current, 'Console metadata bytes changed after preparation')
    hashes = {name: current[name]['sha256'] for name in FILES}
    ensure(receipt.get('metadata_files') == hashes, 'incomplete Console metadata hashes')
    return hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--console', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path)
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--check-current', action='store_true', help='Only verify merged source before native production')
    parser.add_argument('--debian-keyring', type=Path, default=DEFAULT_KEYRING)
    args = parser.parse_args()
    if args.check_current and (args.work_dir or args.receipt):
        parser.error('--check-current cannot prepare or write a receipt')
    if not args.check_current and (args.work_dir is None or args.receipt is None):
        parser.error('preparation requires --work-dir and --receipt')
    try:
        if args.check_current:
            receipt = check_current(args.console, args.debian_keyring)
        else:
            receipt = prepare(args.console, args.work_dir, args.debian_keyring)
            args.receipt.parent.mkdir(parents=True, exist_ok=True)
            args.receipt.write_text(json.dumps(receipt, sort_keys=True, indent=2) + '\n')
    except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # No child stdout/stderr, command environment or credential-bearing diagnostics in workflow logs.
        reason = str(error) if isinstance(error, ValueError) else type(error).__name__
        parser.exit(2, 'Console metadata preparation blocked: ' + reason + '\n')
    print(json.dumps({'status': receipt['status'], 'changed_file_count': len(receipt.get('changed_files', [])),
                      'debian_keyring': receipt['debian_keyring']}))


if __name__ == '__main__':
    main()
