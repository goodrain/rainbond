"""Verify real disconnected acceptance before a candidate becomes public."""
import json
from pathlib import Path
import re
import sys

sys.path.append(str(Path(__file__).resolve().parents[1] / 'cnb-release'))
import continuation_contract as c
from dev_build_proof import sha
from release_build_proof import ARCHES, REPOSITORIES, ROLES

REPOSITORY = 'goodrain/rainbond'
WORKFLOWS = frozenset(('.github/workflows/release-613-acceptance.yml',
                       '.github/workflows/offline-main-acceptance.yml'))
SOURCE_REPOSITORIES = (*REPOSITORIES, 'rainbond-chart')
MAX_METADATA = 4 * 1024**2
MAX_EVIDENCE = 64
CHECKS = ('network_isolated', 'cold_cache', 'install_passed', 'upgrade_passed',
          'source_build_push_pull_http_passed', 'rollback_passed', 'negative_cases_passed',
          'active_environment_persisted', 'frozen_requests_preserved', 'environment_switch_verified')
ONLINE_NEGATIVE_CASES = ('counterfactual_target_not_completed', 'rejected_upgrade_preserves_state')


def source_commits(proof):
    """Keep all five reviewed Git origins, including the actual Chart input."""
    sources = {}
    for name in SOURCE_REPOSITORIES:
        row = proof.get('source_origins', {}).get(name, {})
        c.require(row.get('kind') == 'git'
                  and row.get('repository') == 'https://github.com/goodrain/' + name
                  and c.commit(row.get('commit')), 'five reviewed release Git origins required')
        sources[name] = row['commit']
    return sources


def _not_fixture(value):
    if isinstance(value, dict):
        c.require(all(value.get(key, False) is False for key in
                      ('test_only', 'fixture_only', 'execution_test_only')),
                  'test or fixture execution cannot authorize formal release')
        for child in value.values():
            _not_fixture(child)
    elif isinstance(value, list):
        for child in value:
            _not_fixture(child)


def _artifact(ref, identity=None):
    c.validate_ref(ref, MAX_METADATA)
    c.require(ref.get('kind') == 'github_artifact' and ref.get('repository') == REPOSITORY,
              'original GitHub acceptance artifact required')
    if identity is not None:
        c.require(ref['repository'] == identity['repository'] and ref['run_id'] == identity['run_id']
                  and ref['attempt'] == identity['attempt'], 'acceptance evidence belongs to another run or attempt')


def _read(ref, reader, identity=None):
    _artifact(ref, identity)
    raw = reader.read(ref)
    c.require(isinstance(raw, bytes) and len(raw) == ref['size'] and sha(raw) == ref['sha256'],
              'original acceptance metadata bytes differ')
    value = json.loads(raw)
    c.require(isinstance(value, dict) and value, 'nonempty original acceptance JSON object required')
    _not_fixture(value)
    return value


def _binding(value, expected, *, keys=None):
    for key in keys or expected:
        c.require(value.get(key) == expected[key], 'acceptance candidate binding differs: ' + key)


def _candidate(reference, proof):
    c.require(proof.get('schema_version') == 2
              and proof.get('kind') == 'rainbond-normal-release-platform-producer'
              and proof.get('test_only') is False
              and isinstance(proof.get('tag'), str)
              and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release', proof['tag']),
              'actual formal production candidate required')
    producer = proof.get('producer', {})
    c.validate_identity(producer)
    c.require(producer['repository'] == REPOSITORY
              and producer['workflow_path'] == '.github/workflows/release.yml',
              'normal release candidate producer required')
    c.require(reference.get('repository') == producer['repository']
              and reference.get('run_id') == str(producer['run_id'])
              and reference.get('run_attempt') == producer['attempt']
              and reference.get('workflow_source') == producer['source_sha']
              and reference.get('version') == proof['tag'] and c.digest(reference.get('file_sha256')),
              'acceptance must bind the exact original producer reference')
    c.require(c.digest(proof.get('cnb_manifest_sha256')) and c.digest(proof.get('lock_sha256')),
              'original CNB manifest and lock identities required')
    refs = proof.get('registry_refs')
    c.require(isinstance(refs, list) and len(refs) == 15
              and all(isinstance(row, dict) for row in refs)
              and {row.get('role') for row in refs} == set(ROLES.values()),
              'complete original platform registry references required')
    return {'version': proof['tag'], 'candidate_producer': producer,
            'producer_file_sha256': reference['file_sha256'], 'source_commits': source_commits(proof),
            'cnb_manifest_sha256': proof['cnb_manifest_sha256'], 'lock_sha256': proof['lock_sha256'],
            'registry_refs': refs}


def _evidence(value, expected, architecture):
    # Raw harness diagnostics keep their own shapes. Any identity they expose
    # must still describe this architecture and immutable candidate.
    for key in expected:
        if key in value:
            c.require(value[key] == expected[key], 'raw evidence candidate differs: ' + key)
    if 'architecture' in value:
        c.require(value['architecture'] == architecture, 'raw evidence architecture differs')


def _online_negative_cases(runtime):
    """Only the original measured runtime can prove these native cases.

    Summaries retain their existing refs/checks. A unit PATCH or browser result
    does not substitute for either of these two measured online operations.
    """
    cases = runtime.get('online_negative_required_cases')
    c.require(runtime.get('online_negative_cases_passed') is True
              and isinstance(cases, dict) and set(cases) == set(ONLINE_NEGATIVE_CASES)
              and all(cases[name] is True for name in ONLINE_NEGATIVE_CASES),
              'original runtime must prove both measured online upgrade negative cases')


def validate_acceptance(ref, reference, proof, reader, *, entrypoints_sha256=None):
    """Return the original validated receipt; perform no publishing or dispatch."""
    expected = _candidate(reference, proof)
    value = _read(ref, reader)
    staged = value.get('entrypoints_sha256')
    c.require(c.digest(staged) and (entrypoints_sha256 is None or staged == entrypoints_sha256),
              'acceptance must bind the exact original public entrypoint bundle')
    expected['entrypoints_sha256'] = staged
    c.require(value.get('schema_version') == 1 and value.get('kind') == 'rainbond-release-acceptance'
              and value.get('ready') is True and value.get('test_only') is False,
              'real complete formal release acceptance required')
    _binding(value, expected)
    identity = value.get('producer', {})
    c.validate_identity(identity)
    c.require(identity['repository'] == REPOSITORY and identity['workflow_path'] in WORKFLOWS
              and identity['source_sha'] == expected['source_commits']['rainbond'],
              'acceptance must execute an approved workflow at the candidate Core source')
    _artifact(ref, identity)
    records = reader.records(identity)
    c.require(records['run'].get('head_branch') == 'main'
              and records['run'].get('event') == 'workflow_dispatch',
              'acceptance must come from the actual main dispatch')
    jobs = {}
    for name in ('release-acceptance', *('acceptance (' + arch + ')' for arch in ARCHES)):
        matches = [job for job in records['jobs'] if job.get('name') == name]
        c.require(len(matches) == 1, 'one original successful acceptance job required: ' + name)
        jobs[name] = matches[0]['id']
    c.validate_jobs(records, identity, jobs, final_parent=True)
    architectures = value.get('architectures')
    c.require(isinstance(architectures, dict) and set(architectures) == set(ARCHES),
              'both native disconnected acceptance receipts required')
    for architecture in ARCHES:
        child = _read(architectures[architecture], reader, identity)
        c.require(child.get('schema_version') == 1
                  and child.get('kind') == 'rainbond-disconnected-release-acceptance'
                  and child.get('architecture') == architecture and child.get('producer') == identity
                  and child.get('platform_deployed') is True
                  and child.get('test_only') is False and child.get('ready') is True
                  and all(child.get(name) is True for name in CHECKS),
                  'all real disconnected installation, upgrade and business checks must pass')
        _binding(child, expected)
        package = _read(child.get('package_set_ref'), reader, identity)
        c.require(package.get('schema_version') == 1 and package.get('kind') == 'rainbond-release-package-set'
                  and package.get('architecture') == architecture and package.get('producer') == identity,
                  'original architecture-specific package set required')
        _binding(package, expected, keys=('version', 'candidate_producer', 'cnb_manifest_sha256', 'lock_sha256'))
        _evidence(package, expected, architecture)
        evidence_refs = child.get('evidence_refs')
        c.require(isinstance(evidence_refs, list) and 0 < len(evidence_refs) <= MAX_EVIDENCE,
                  'bounded original acceptance evidence refs required')
        seen = set(); runtime_records = []
        for evidence_ref in evidence_refs:
            _artifact(evidence_ref, identity)
            key = (evidence_ref['artifact_id'], evidence_ref['file'])
            c.require(key not in seen, 'duplicate acceptance evidence ref')
            seen.add(key)
            original = _read(evidence_ref, reader, identity)
            _evidence(original, expected, architecture)
            if evidence_ref['file'] == 'evidence/runtime-result.json':
                runtime_records.append(original)
        c.require(len(runtime_records) == 1, 'one original disconnected runtime result is required')
        runtime = runtime_records[0]
        c.require(runtime.get('kind') == 'rainbond-disconnected-runtime-evidence'
                  and runtime.get('architecture') == architecture
                  and runtime.get('entrypoints_sha256') == expected['entrypoints_sha256']
                  and runtime.get('ready') is True and runtime.get('platform_deployed') is True
                  and all(runtime.get(name) is True and runtime[name] == child[name] for name in CHECKS),
                  'original disconnected runtime result must prove every accepted child check')
        _online_negative_cases(runtime)
    return value
