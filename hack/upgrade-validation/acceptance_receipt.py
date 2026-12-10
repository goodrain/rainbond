"""Seal and aggregate only original same-run acceptance artifacts; never publish."""
import argparse
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT / 'release'))
sys.path.append(str(ROOT / 'cnb-release'))
import continuation_contract as c
import offline_inputs
import offline_wire
import workflow_receipts
from release_build_proof import ARCHES, REPOSITORIES, ROLES, decode, encode

REPOSITORY = 'goodrain/rainbond'
WORKFLOW = '.github/workflows/release-613-acceptance.yml'
SOURCE_REPOSITORIES = (*REPOSITORIES, 'rainbond-chart')
MAX_METADATA = 4 * 1024**2
MAX_EVIDENCE = 64
RUNTIME_FILE = 'evidence/runtime-result.json'
RUNTIME_KIND = 'rainbond-disconnected-runtime-evidence'
CHECKS = ('network_isolated', 'cold_cache', 'install_passed', 'upgrade_passed',
          'source_build_push_pull_http_passed', 'rollback_passed', 'negative_cases_passed',
          'active_environment_persisted', 'frozen_requests_preserved', 'environment_switch_verified')
ONLINE_CASES = ('counterfactual_target_not_completed', 'rejected_upgrade_preserves_state')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _same(left, right):
    # Python equality treats True as 1; immutable JSON identities must not.
    return json.dumps(left, sort_keys=True, separators=(',', ':')) == json.dumps(right, sort_keys=True, separators=(',', ':'))


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        c.require(key not in value, 'duplicate JSON fields rejected')
        value[key] = item
    return value


def _json(raw):
    c.require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_METADATA, 'bounded original metadata required')
    value = json.loads(raw, object_pairs_hook=_pairs)
    c.require(isinstance(value, dict) and value, 'nonempty metadata object required')
    return value


def _not_fixture(value):
    if isinstance(value, dict):
        c.require(all(value.get(key, False) is False for key in
                  ('test_only', 'fixture_only', 'execution_test_only')), 'fixture execution cannot authorize release')
        for item in value.values():
            _not_fixture(item)
    elif isinstance(value, list):
        for item in value:
            _not_fixture(item)


def _artifact(reference, producer=None):
    c.validate_ref(reference, MAX_METADATA)
    c.require(reference['kind'] == 'github_artifact' and reference['repository'] == REPOSITORY,
              'original GitHub metadata required')
    if producer is not None:
        c.require(all(reference[key] == producer[key] for key in ('repository', 'run_id', 'attempt')),
                  'artifact belongs to another run or attempt')


def _read(reference, reader, producer=None):
    _artifact(reference, producer)
    raw = reader.read(reference)
    c.require(isinstance(raw, bytes) and len(raw) == reference['size'] and sha(raw) == reference['sha256'],
              'original artifact file bytes differ')
    value = _json(raw)
    _not_fixture(value)
    return value


def _binding(value, expected, keys=None):
    for key in keys or expected:
        c.require(_same(value.get(key), expected[key]), 'candidate identity differs: ' + key)


def identity(environment):
    """The caller's actual workflow identity; candidate-source matching is separate."""
    c.require(environment.get('GITHUB_REPOSITORY') == REPOSITORY
              and environment.get('GITHUB_EVENT_NAME') == 'workflow_dispatch', 'official dispatch required')
    for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT'):
        c.require(re.fullmatch('[1-9][0-9]*', environment.get(key, '')) is not None, 'actual run and attempt required')
    source = environment.get('GITHUB_SHA')
    c.require(c.commit(source) and environment.get('GITHUB_WORKFLOW_SHA', source) == source,
              'workflow and checked out dispatch source must match')
    value = {'repository': REPOSITORY, 'run_id': int(environment['GITHUB_RUN_ID']),
             'attempt': int(environment['GITHUB_RUN_ATTEMPT']), 'source_sha': source, 'workflow_path': WORKFLOW}
    c.validate_identity(value)
    return value


def _run(producer, reader):
    records = reader.records(producer)
    run = records.get('run', {})
    c.require(run.get('head_branch') == 'main' and run.get('event') == 'workflow_dispatch'
              and run.get('status') == 'in_progress' and run.get('conclusion') is None,
              'current main acceptance dispatch must be running')
    c.require(run.get('id') == producer['run_id'] and run.get('run_attempt') == producer['attempt']
              and run.get('head_sha') == producer['source_sha'] and run.get('path') == WORKFLOW
              and run.get('repository', {}).get('full_name') == REPOSITORY, 'actual dispatch identity differs')
    return records


def _entrypoints_sha256(reference, proof, reader):
    """Bind the original staged installer/chart/feed, never regenerated metadata."""
    try:
        import release_entrypoints
    except ImportError:
        raise ValueError('original entrypoint verification helper unavailable') from None
    with tempfile.TemporaryDirectory(prefix='acceptance-entrypoints-') as directory:
        verified = release_entrypoints.fetch_from_verified(reference, proof, reader, Path(directory))
        original = _local(directory, 'entrypoints.json')
        value = _json(original)
        c.require(_same(value, verified) and type(value.get('schema_version')) is int and value['schema_version'] == 1
                  and value.get('kind') == 'rainbond-release-entrypoints'
                  and value.get('ready') is True and value.get('test_only') is False,
                  'materialized original entrypoint metadata differs')
        return sha(original)


def load_candidate(encoded, reader):
    """Read and validate the original completed native16 production candidate."""
    reference = decode(encoded)
    c.require(isinstance(reference, dict) and reference.get('schema_version') == 1
              and reference.get('repository') == REPOSITORY
              and re.fullmatch('[1-9][0-9]*', reference.get('run_id', '')) is not None,
              'original producer reference required')
    c.require(type(reference.get('schema_version')) is int and c.positive(reference.get('run_attempt'))
              and c.positive(reference.get('artifact_id')) and c.positive(reference.get('size')),
              'typed producer reference numbers required')
    platform = reference.get('offline_inputs', {}).get('platform', {})
    original = platform.get('provenance')
    _artifact(original)
    c.require(original['repository'] == reference['repository'] and str(original['run_id']) == reference['run_id']
              and original['attempt'] == reference.get('run_attempt')
              and original['artifact_id'] == reference.get('artifact_id') and original['name'] == reference.get('artifact_name')
              and original['file'] == reference.get('file_name') == 'release-provenance.json'
              and original['sha256'] == reference.get('file_sha256')
              and original['size'] == reference.get('size'), 'producer reference file binding differs')
    proof = _read(original, reader)
    producer = proof.get('producer', {})
    c.validate_identity(producer)
    c.require(proof.get('schema_version') == 2 and proof.get('kind') == 'rainbond-normal-release-platform-producer'
              and proof.get('test_only') is False and producer['repository'] == REPOSITORY
              and producer['workflow_path'] == '.github/workflows/release.yml'
              and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release', proof.get('tag', '')) is not None,
              'normal formal native producer required')
    c.require(platform.get('producer') == producer and str(producer['run_id']) == reference['run_id']
              and producer['attempt'] == reference['run_attempt']
              and producer['source_sha'] == reference.get('workflow_source')
              and proof['tag'] == reference.get('version'), 'original candidate producer identity differs')
    jobs = platform.get('native_jobs')
    c.validate_job_map(jobs, (role + '/' + arch for role in ROLES.values() for arch in ARCHES))
    records = reader.records(producer)
    c.require(records['run'].get('head_branch') == 'main' and records['run'].get('event') == 'workflow_dispatch',
              'candidate must come from main dispatch')
    rows = records['jobs']
    aggregate = [row for row in rows if row.get('name') == 'producer-receipt' or row.get('name', '').endswith(' / producer-receipt')]
    c.require(len(aggregate) == 1 and c.positive(aggregate[0].get('id')), 'one original producer aggregate required')
    for component, role in ROLES.items():
        for arch in ARCHES:
            selected = [row for row in rows if row.get('id') == jobs[role + '/' + arch]]
            expected_name = 'native-' + component + '-' + arch
            c.require(len(selected) == 1 and (selected[0].get('name') == expected_name
                      or selected[0].get('name', '').endswith(' / ' + expected_name)), 'native job identity differs')
    c.validate_jobs(records, producer, {**jobs, 'producer-aggregate': aggregate[0]['id']}, final_parent=True)
    sources = {}
    for name in SOURCE_REPOSITORIES:
        row = proof.get('source_origins', {}).get(name, {})
        c.require(row.get('kind') == 'git' and row.get('repository') == 'https://github.com/goodrain/' + name
                  and c.commit(row.get('commit')), 'five reviewed Git source origins required')
        sources[name] = row['commit']
    c.require(c.digest(proof.get('cnb_manifest_sha256')) and c.digest(proof.get('lock_sha256')),
              'candidate manifest and lock required')
    references = proof.get('registry_refs')
    c.require(isinstance(references, list) and len(references) == 15
              and all(isinstance(row, dict) and re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', row.get('reference', '')) for row in references)
              and {row.get('role') for row in references} == set(ROLES.values()), 'full pinned platform graph required')
    expected = {'version': proof['tag'], 'candidate_producer': producer, 'producer_file_sha256': original['sha256'],
                'source_commits': sources, 'cnb_manifest_sha256': proof['cnb_manifest_sha256'],
                'lock_sha256': proof['lock_sha256'], 'registry_refs': references}
    expected['entrypoints_sha256'] = _entrypoints_sha256(reference, proof, reader)
    c.require(c.digest(expected['entrypoints_sha256']), 'original entrypoint manifest SHA256 required')
    return reference, proof, expected


def _evidence(value, expected, architecture):
    _not_fixture(value)
    for key in expected:
        if key in value:
            c.require(_same(value[key], expected[key]), 'raw evidence candidate differs: ' + key)
    if 'architecture' in value:
        c.require(value['architecture'] == architecture, 'raw evidence architecture differs')


def _runtime(value, child, expected, architecture):
    """A complete original runtime result is mandatory; diagnostics cannot replace it."""
    _evidence(value, expected, architecture)
    c.require(type(value.get('schema_version')) is int and value['schema_version'] == 1
              and value.get('kind') == RUNTIME_KIND and value.get('ready') is True
              and value.get('platform_deployed') is True
              and value.get('database_only', False) is False
              and c.digest(expected.get('entrypoints_sha256'))
              and value.get('entrypoints_sha256') == expected['entrypoints_sha256']
              and all(value.get(name) is True and value[name] is child.get(name) for name in CHECKS),
              'original complete disconnected runtime execution required')
    if 'producer' in value:
        c.require(_same(value['producer'], child['producer']), 'runtime acceptance producer differs')
    cases = value.get('online_negative_required_cases')
    c.require(value.get('online_negative_cases_passed') is True and isinstance(cases, dict)
              and set(cases) == set(ONLINE_CASES) and all(cases[name] is True for name in ONLINE_CASES),
              'original runtime must contain both bounded native online observations')


def _child(value, expected, producer, architecture):
    c.require(type(value.get('schema_version')) is int and value['schema_version'] == 1
              and value.get('kind') == 'rainbond-disconnected-release-acceptance'
              and value.get('architecture') == architecture and _same(value.get('producer'), producer)
              and value.get('platform_deployed') is True and value.get('ready') is True and value.get('test_only') is False
              and all(value.get(key) is True for key in CHECKS), 'complete actual disconnected acceptance required')
    _not_fixture(value)
    _binding(value, expected)


def _package(value, expected, producer, architecture):
    c.require(type(value.get('schema_version')) is int and value['schema_version'] == 1
              and value.get('kind') == 'rainbond-release-package-set'
              and value.get('architecture') == architecture and _same(value.get('producer'), producer),
              'original architecture-specific package set required')
    _binding(value, expected, ('version', 'candidate_producer', 'cnb_manifest_sha256', 'lock_sha256'))
    _evidence(value, expected, architecture)


def _local(directory, filename):
    c.relative(filename)
    root = Path(directory).absolute()
    path = root / filename
    c.require(not root.is_symlink() and not path.is_symlink()
              and all(not parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents)
              and path.is_file() and path.stat().st_size <= MAX_METADATA, 'safe local metadata file required')
    return path.read_bytes()


def _uploaded(artifact_id, name, producer, reader):
    c.require(c.positive(artifact_id) and isinstance(name, str) and re.fullmatch('[A-Za-z0-9_.-]{1,200}', name),
              'actual uploaded artifact identity required')
    base = '/repos/' + REPOSITORY + '/actions/artifacts/' + str(artifact_id)
    item = reader.api(base)
    c.require(item.get('id') == artifact_id and item.get('name') == name and item.get('expired') is False
              and item.get('workflow_run', {}).get('id') == producer['run_id']
              and item['workflow_run'].get('head_sha') == producer['source_sha']
              and c.positive(item.get('size_in_bytes')) and item['size_in_bytes'] <= workflow_receipts.MAX_ZIP
              and re.fullmatch('sha256:[a-f0-9]{64}', item.get('digest', '')), 'actual evidence artifact identity differs')
    url = offline_inputs.storage_redirect(reader.api(base + '/zip')['redirect'])
    body = reader.public(url, item['size_in_bytes'])
    c.require(isinstance(body, bytes) and len(body) == item['size_in_bytes']
              and 'sha256:' + sha(body) == item['digest'], 'original evidence ZIP bytes differ')
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
    c.require(0 < len(names) <= MAX_EVIDENCE + 2, 'bounded metadata-only artifact required')
    files = {}
    for filename in names:
        _, original = workflow_receipts.metadata(body, filename)  # Checks the entire ZIP graph, including symlinks.
        value = _json(original)
        reference = {'kind': 'github_artifact', 'repository': REPOSITORY, 'run_id': producer['run_id'],
                     'attempt': producer['attempt'], 'artifact_id': artifact_id, 'name': name, 'file': filename,
                     'sha256': sha(original), 'size': len(original)}
        _artifact(reference, producer)
        files[filename] = (original, value, reference)
    return files


def seal(encoded, directory, artifact_id, name, environment, reader):
    """Attach immutable evidence refs after the evidence-only upload, before child upload."""
    _, _, expected = load_candidate(encoded, reader)
    producer = identity(environment)
    c.require(producer['source_sha'] == expected['source_commits']['rainbond'], 'acceptance source differs from candidate')
    _run(producer, reader)
    files = _uploaded(artifact_id, name, producer, reader)
    c.require('child-draft.json' in files and 'package-set.json' in files, 'original draft and package set required')
    names = sorted(filename for filename in files if filename.startswith('evidence/') and filename.endswith('.json'))
    c.require(names and len(names) < MAX_EVIDENCE and set(files) == {'child-draft.json', 'package-set.json', *names},
              'bounded raw JSON evidence required')
    for filename, (body, _, _) in files.items():
        c.require(_local(directory, filename) == body, 'local metadata differs from original uploaded evidence')
    value = files['child-draft.json'][1]
    architecture = value.get('architecture')
    c.require(architecture in ARCHES, 'native architecture required')
    _child(value, expected, producer, architecture)
    c.require('package_set_ref' not in value and 'evidence_refs' not in value, 'draft cannot supply its own artifact refs')
    _package(files['package-set.json'][1], expected, producer, architecture)
    for filename in names:
        _evidence(files[filename][1], expected, architecture)
    c.require(RUNTIME_FILE in names
              and [filename for filename in names if files[filename][1].get('kind') == RUNTIME_KIND] == [RUNTIME_FILE],
              'one original runtime-result evidence file required')
    _runtime(files[RUNTIME_FILE][1], value, expected, architecture)
    result = copy.deepcopy(value)
    result['package_set_ref'] = files['package-set.json'][2]
    result['evidence_refs'] = [files['child-draft.json'][2], *(files[filename][2] for filename in names)]
    return result


def bind(directory, artifact_id, name, filename, environment, reader):
    """Construct a typed ref only after comparing local bytes with the uploaded ZIP."""
    producer = identity(environment)
    _run(producer, reader)
    files = _uploaded(artifact_id, name, producer, reader)
    c.require(filename in files, 'uploaded metadata file missing')
    body, value, reference = files[filename]
    c.require(_local(directory, filename) == body, 'local and original uploaded metadata bytes differ')
    _not_fixture(value)
    c.require(_same(value.get('producer'), producer), 'uploaded receipt producer differs')
    return reference


def assemble(encoded, parts, environment, reader):
    """Allow finished native jobs while this aggregate job is still in progress."""
    _, _, expected = load_candidate(encoded, reader)
    producer = identity(environment)
    c.require(producer['source_sha'] == expected['source_commits']['rainbond']
              and environment.get('GITHUB_JOB') == 'release-acceptance', 'candidate aggregate job required')
    records = _run(producer, reader)
    jobs = {}
    for arch in ARCHES:
        matches = [row for row in records['jobs'] if row.get('name') == 'acceptance (' + arch + ')']
        c.require(len(matches) == 1, 'one actual architecture acceptance job required')
        jobs[arch] = matches[0]['id']
    c.validate_jobs(records, producer, jobs)
    aggregate = [row for row in records['jobs'] if row.get('name') == 'release-acceptance']
    c.require(len(aggregate) == 1 and aggregate[0].get('status') == 'in_progress'
              and aggregate[0].get('conclusion') is None and aggregate[0].get('run_id') == producer['run_id']
              and aggregate[0].get('run_attempt') == producer['attempt'], 'current aggregate job must be executing')
    c.require(isinstance(parts, dict) and set(parts) == set(ARCHES), 'both native child typed refs required')
    for arch in ARCHES:
        child = _read(parts[arch], reader, producer)
        _child(child, expected, producer, arch)
        _package(_read(child.get('package_set_ref'), reader, producer), expected, producer, arch)
        references = child.get('evidence_refs')
        c.require(isinstance(references, list) and 0 < len(references) <= MAX_EVIDENCE, 'original raw evidence refs required')
        seen = set()
        runtime_count = 0
        for reference in references:
            value = _read(reference, reader, producer)
            key = (reference['artifact_id'], reference['file'])
            c.require(key not in seen, 'duplicate raw evidence ref rejected')
            seen.add(key)
            _evidence(value, expected, arch)
            if reference['file'] == RUNTIME_FILE or value.get('kind') == RUNTIME_KIND:
                c.require(reference['file'] == RUNTIME_FILE and value.get('kind') == RUNTIME_KIND,
                          'runtime result filename and kind must agree')
                _runtime(value, child, expected, arch)
                runtime_count += 1
        c.require(runtime_count == 1, 'one original complete runtime result required per architecture')
    return {'schema_version': 1, 'kind': 'rainbond-release-acceptance', **copy.deepcopy(expected),
            'producer': producer, 'architectures': copy.deepcopy(parts), 'ready': True, 'test_only': False}


def _write(path, value):
    destination = Path(path)
    c.require(not destination.exists() and not destination.is_symlink(), 'refusing to overwrite receipt')
    body = json.dumps(value, sort_keys=True, separators=(',', ':')).encode() + b'\n'
    c.require(len(body) <= MAX_METADATA, 'receipt exceeds bound')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open('xb') as output:
        output.write(body)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('assemble', 'seal', 'bind'):
        command = commands.add_parser(name)
        command.add_argument('--cache')
        if name in ('assemble', 'seal'):
            command.add_argument('--producer-ref-ap', required=True)
            command.add_argument('--output', required=True)
        if name == 'assemble':
            command.add_argument('--parts', required=True, help='JSON file mapping amd64 and arm64 to original child typed refs')
        else:
            command.add_argument('--directory', required=True)
            command.add_argument('--artifact-id', type=int, required=True)
            command.add_argument('--artifact-name', required=True)
        if name == 'bind':
            command.add_argument('--file', default='child.json')
            command.add_argument('--output-ref', required=True)
    args = parser.parse_args(argv)
    cache = Path(args.cache or os.environ.get('RUNNER_TEMP', '.')) / 'acceptance-resolved'
    reader = offline_inputs.Resolver(cache, os.environ)
    if args.command == 'assemble':
        parts = _json(_local(Path(args.parts).parent, Path(args.parts).name))
        _write(args.output, assemble(args.producer_ref_ap, parts, os.environ, reader))
    elif args.command == 'seal':
        _write(args.output, seal(args.producer_ref_ap, args.directory, args.artifact_id, args.artifact_name, os.environ, reader))
    else:
        reference = bind(args.directory, args.artifact_id, args.artifact_name, args.file, os.environ, reader)
        _write(args.output_ref, reference)
        print(offline_wire.encode_ref(reference))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, zipfile.BadZipFile) as error:
        raise SystemExit('acceptance receipt rejected: ' + type(error).__name__) from None
