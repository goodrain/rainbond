"""Canonical static bootstrap blueprint, derived from verified producer inputs.

The producer/validator use the existing canonical upgrade-policy loader. ``load``
authenticates original metadata through the caller's bounded reader; actual
storage/runtime observations belong to callers. A blueprint never contains future
cluster identities or readiness claims.
"""
import copy
import datetime
import hashlib
import json
import os
import re

from assets import c, platform_upgrade_components

HEADER_FIELDS = ('version', 'candidate_producer', 'producer_file_sha256', 'source_commits',
                 'cnb_manifest_sha256', 'lock_sha256', 'registry_refs')
SOURCES = ('rainbond', 'rainbond-console', 'rainbond-ui', 'rainbond-operator', 'rainbond-chart')
PAYLOAD_FIELDS = ('schema_version', 'kind', *HEADER_FIELDS, 'namespace', 'release',
                  'chart_ref', 'entrypoints_ref', 'pvc', 'trust', 'values')
IMAGE = re.compile(r'[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/[a-z0-9._/-]+(?::[A-Za-z0-9_][A-Za-z0-9_.-]*)?@sha256:[a-f0-9]{64}\Z')
NAME = re.compile(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*\Z')


def require(ok, reason='bootstrap blueprint rejected'):
    if not ok:
        raise ValueError(reason)


def _name(value):
    return isinstance(value, str) and 0 < len(value) <= 253 and NAME.fullmatch(value) is not None


def _image(value):
    return (isinstance(value, str) and IMAGE.fullmatch(value) is not None
            and ('.' in value.split('/')[0] or ':' in value.split('/')[0]
                 or value.split('/')[0] == 'localhost'))


def _primary(proof, role):
    require(isinstance(proof, dict) and isinstance(proof.get('images'), dict)
            and isinstance(proof.get('registry_refs'), list), 'verified original image proof required')
    row = proof['images'].get(role)
    require(isinstance(row, dict) and _image(row.get('image')), 'original immutable image role required')
    return row['image']


def _approved(proof, role, reference, *, aliases=True):
    primary = _primary(proof, role)
    allowed = {primary}
    for row in proof['registry_refs']:
        c.exact(row, ('role', 'reference', 'alias_of'))
        if aliases and row['role'] == role and row['alias_of'] == primary:
            require(_image(row['reference']), 'original immutable image alias required')
            allowed.add(row['reference'])
    # Different registry indexes can represent the producer-verified same graph.
    # Only exact same-role references authorize them; digest suffixes never do.
    require(_image(reference) and reference in allowed, 'image is not an exact approved role reference')


def expected_binding(expected):
    """Copy only the seven already verified producer fields; never invent hashes."""
    require(isinstance(expected, dict) and all(key in expected for key in HEADER_FIELDS))
    result = copy.deepcopy({key: expected[key] for key in HEADER_FIELDS})
    require(isinstance(result['version'], str) and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release', result['version']))
    c.validate_identity(result['candidate_producer'])
    require(result['candidate_producer']['repository'] == 'goodrain/rainbond'
            and result['candidate_producer']['workflow_path'] == '.github/workflows/release.yml')
    require(all(c.digest(result[key]) for key in ('producer_file_sha256', 'cnb_manifest_sha256', 'lock_sha256')))
    c.exact(result['source_commits'], SOURCES)
    require(all(c.commit(value) for value in result['source_commits'].values()), 'five exact source commits required')
    references = result['registry_refs']
    require(isinstance(references, list) and references, 'original registry references required')
    for row in references:
        c.exact(row, ('role', 'reference', 'alias_of'))
        require(row['role'] in c.ROLES and _image(row['reference'])
                and (row['alias_of'] is None or _image(row['alias_of'])))
    return result


def _binding(expected, proof):
    header = expected_binding(expected)
    require(isinstance(proof, dict) and type(proof.get('schema_version')) is int and proof['schema_version'] == 2
            and proof.get('kind') == 'rainbond-normal-release-platform-producer' and proof.get('test_only') is False,
            'original normal producer proof required')
    c.validate_identity(proof.get('producer'))
    for field, original in (('version', 'tag'), ('candidate_producer', 'producer'),
                            ('registry_refs', 'registry_refs'), ('cnb_manifest_sha256', 'cnb_manifest_sha256'),
                            ('lock_sha256', 'lock_sha256')):
        require(header[field] == proof.get(original), 'blueprint header uses another producer proof')
    origins = proof.get('source_origins')
    require(isinstance(origins, dict))
    for name in SOURCES:
        row = origins.get(name)
        require(isinstance(row, dict) and row.get('kind') == 'git'
                and row.get('repository') == 'https://github.com/goodrain/' + name
                and row.get('commit') == header['source_commits'][name], 'original five source origins differ')
    return header


def _ref(value, header):
    c.validate_ref(value)
    producer = header['candidate_producer']
    require(value['kind'] == 'github_artifact'
            and value['repository'] == producer['repository'] and value['run_id'] == producer['run_id']
            and value['attempt'] == producer['attempt'], 'original candidate artifact reference required')


def _pvc(value):
    c.exact(value, ('name', 'access_modes', 'storage_gi', 'storage_class', 'storage_class_policy'))
    require(_name(value['name']) and value['access_modes'] in (['ReadWriteOnce'], ['ReadWriteMany'])
            and type(value['storage_gi']) is int and value['storage_gi'] > 0
            and isinstance(value['storage_class'], str), 'explicit valid PVC policy required')
    if value['storage_class_policy'] == 'existing-default':
        require(value['storage_class'] == '', 'existing-default must leave the storage class empty')
    else:
        require(value['storage_class_policy'] == 'explicit-existing' and _name(value['storage_class']),
                'an explicit existing storage class is required')


def validate_values(value, version, runner_image, *, proof):
    """Validate the one static five-field Helm blueprint; no runtime facts allowed."""
    c.exact(value, ('Cluster', 'offlineUpgrade', 'operator', 'Component', 'mqRetention'))
    c.exact(value['Cluster'], ('installVersion',))
    c.exact(value['offlineUpgrade'], ('enabled', 'existingClaim', 'storageGi', 'storageClass', 'runnerImage'))
    offline = value['offlineUpgrade']
    require(value['Cluster']['installVersion'] == version and offline['enabled'] is True
            and _name(offline['existingClaim']) and type(offline['storageGi']) is int and offline['storageGi'] > 0
            and isinstance(offline['storageClass'], str) and (offline['storageClass'] == '' or _name(offline['storageClass']))
            and runner_image == _primary(proof, 'rbd-api') and offline['runnerImage'] == runner_image,
            'original API runner and explicit storage values required')
    c.exact(value['mqRetention'], ('enabled',))
    require(value['mqRetention']['enabled'] is True, 'only static MQ retention enablement is allowed')
    c.exact(value['operator'], ('image',))
    _approved(proof, 'rainbond-operator', value['operator']['image'], aliases=False)
    mapping = platform_upgrade_components()
    c.exact(value['Component'], (component.replace('-', '_') for component in mapping))
    for component, role in mapping.items():
        image = value['Component'][component.replace('-', '_')]
        c.exact(image, ('image',))
        _approved(proof, role, image['image'])


def _scope(namespace, release):
    require(namespace == 'rbd-system' and release == 'rainbond', 'explicit supported namespace and release required')


def validate(value, expected, proof, *, public_trust_sha256, entrypoints_ref=None, chart_ref=None):
    """Check an original blueprint against independent expected and trust inputs."""
    c.exact(value, PAYLOAD_FIELDS)
    require(type(value['schema_version']) is int and value['schema_version'] == 1
            and value['kind'] == 'rainbond-bootstrap-blueprint')
    header = _binding(expected, proof)
    require(expected_binding(value) == header, 'whole blueprint header differs')
    require(c.digest(public_trust_sha256), 'protected public trust SHA256 required')
    _scope(value['namespace'], value['release'])
    for name, supplied in (('entrypoints_ref', entrypoints_ref), ('chart_ref', chart_ref)):
        _ref(value[name], header)
        if supplied is not None:
            _ref(supplied, header)
        require(supplied is None or value[name] == supplied, 'original artifact reference differs')
    _pvc(value['pvc'])
    c.exact(value['trust'], ('config_map', 'public_trust_sha256'))
    require(value['trust'] == {'config_map': 'rbd-offline-trust', 'public_trust_sha256': public_trust_sha256},
            'blueprint cannot authorize its own public trust')
    validate_values(value['values'], header['version'], _primary(proof, 'rbd-api'), proof=proof)
    offline = value['values']['offlineUpgrade']; pvc = value['pvc']
    require((offline['existingClaim'], offline['storageGi'], offline['storageClass'])
            == (pvc['name'], pvc['storage_gi'], pvc['storage_class']), 'PVC policy and static values differ')
    return value


def make(expected, proof, policy, entrypoints_ref, chart_ref, upgrade_images, *, public_trust_sha256):
    """Build a blueprint from verified context, explicit policy and actual feed pins."""
    c.exact(policy, ('namespace', 'release', 'pvc', 'image_selection', 'trust'))
    _scope(policy['namespace'], policy['release']); _pvc(policy['pvc'])
    c.exact(policy['trust'], ('config_map',))
    require(policy['trust']['config_map'] == 'rbd-offline-trust')
    c.exact(policy['image_selection'], ('operator', 'components', 'runner'))
    require(policy['image_selection'] == {'operator': 'primary', 'components': 'upgrade-feed',
                                         'runner': 'candidate-api-primary'}, 'explicit image selectors required')
    header = _binding(expected, proof)
    _ref(entrypoints_ref, header); _ref(chart_ref, header)
    mapping = platform_upgrade_components(); c.exact(upgrade_images, mapping)
    for component, role in mapping.items():
        _approved(proof, role, upgrade_images[component])
    pvc = policy['pvc']
    values = {'Cluster': {'installVersion': header['version']},
        'offlineUpgrade': {'enabled': True, 'existingClaim': pvc['name'], 'storageGi': pvc['storage_gi'],
                          'storageClass': pvc['storage_class'], 'runnerImage': _primary(proof, 'rbd-api')},
        'operator': {'image': _primary(proof, 'rainbond-operator')},
        'Component': {component.replace('-', '_'): {'image': upgrade_images[component]} for component in mapping},
        'mqRetention': {'enabled': True}}
    result = {'schema_version': 1, 'kind': 'rainbond-bootstrap-blueprint', **header,
        'namespace': policy['namespace'], 'release': policy['release'], 'chart_ref': copy.deepcopy(chart_ref),
        'entrypoints_ref': copy.deepcopy(entrypoints_ref), 'pvc': copy.deepcopy(pvc),
        'trust': {'config_map': 'rbd-offline-trust', 'public_trust_sha256': public_trust_sha256}, 'values': values}
    return validate(result, expected, proof, public_trust_sha256=public_trust_sha256,
                    entrypoints_ref=entrypoints_ref, chart_ref=chart_ref)


def _timestamp(value):
    require(isinstance(value, str) and re.fullmatch(
        r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)', value),
        'actual UTC API timestamp required')
    parsed = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc) <= parsed
            <= datetime.datetime.now(datetime.timezone.utc), 'future API timestamps are not source evidence')
    return parsed


def _origin(reader, reference, header):
    base = '/repos/' + reference['repository'] + '/actions/artifacts/' + str(reference['artifact_id'])
    artifact = reader.api(base)
    workflow = artifact.get('workflow_run', {})
    core_sha = header['source_commits']['rainbond']
    require(isinstance(artifact.get('digest'), str) and re.fullmatch(r'sha256:[a-f0-9]{64}', artifact['digest']),
            'original co-artifact digest required')
    require(type(artifact.get('id')) is int and artifact['id'] == reference['artifact_id']
            and artifact.get('name') == reference['name'] and artifact.get('expired') is False
            and c.positive(artifact.get('size_in_bytes'))
            and type(workflow.get('id')) is int and workflow['id'] == reference['run_id']
            and workflow.get('head_sha') == core_sha, 'original controlled artifact metadata differs')
    run = reader.api('/repos/' + reference['repository'] + '/actions/runs/' + str(reference['run_id'])
                     + '/attempts/' + str(reference['attempt']))
    identity = {'repository': run.get('repository', {}).get('full_name'), 'run_id': run.get('id'),
                'attempt': run.get('run_attempt'), 'source_sha': run.get('head_sha'), 'workflow_path': run.get('path')}
    c.validate_identity(identity)
    require(identity['repository'] == reference['repository'] and identity['run_id'] == reference['run_id']
            and identity['attempt'] == reference['attempt'] and identity['source_sha'] == core_sha
            and run.get('head_branch') == 'main' and run.get('status') == 'completed'
            and run.get('conclusion') == 'success'
            and identity['workflow_path'] in os.environ.get('OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS', '').split(','),
            'actual controlled main workflow success required')
    created = _timestamp(artifact.get('created_at'))
    started = _timestamp(run.get('run_started_at')); finished = _timestamp(run.get('updated_at'))
    require(started <= created <= finished, 'artifact upload is outside the actual requested attempt window')
    return (identity, artifact['id'], artifact['name'], artifact['size_in_bytes'], workflow['id'], workflow['head_sha'],
            artifact['digest'], artifact['created_at'], run['run_started_at'], run['updated_at'])


def load(reader, ref, expected, proof, *, public_trust_sha256):
    """Authenticate an original blueprint through a caller-supplied bounded reader.

    The reader must bound/co-artifact-verify its own transport. This helper reads
    at most an 8 MiB typed metadata file and never imports a transport adapter.
    The blueprint publisher can be a different controlled run from the original
    normal candidate; its actual main workflow and Core source are checked here.
    """
    try:
        header = _binding(expected, proof)
        c.validate_ref(ref, max_bytes=c.MAX_META)
        require(ref['kind'] == 'github_artifact' and ref['repository'] == header['candidate_producer']['repository']
                and callable(getattr(reader, 'read', None)) and callable(getattr(reader, 'api', None)))
        identity = _origin(reader, ref, header)
        raw = reader.read(ref)
        require(isinstance(raw, bytes) and len(raw) == ref['size']
                and hashlib.sha256(raw).hexdigest() == ref['sha256'], 'original blueprint file bytes differ')
        def unique(pairs):
            result = {}
            for key, item in pairs:
                require(key not in result, 'duplicate blueprint field')
                result[key] = item
            return result
        def constant(_value):
            raise ValueError('non-finite blueprint number')
        value = json.loads(raw, object_pairs_hook=unique, parse_constant=constant)
        validate(value, expected, proof, public_trust_sha256=public_trust_sha256)
        require(_origin(reader, ref, header) == identity, 'original blueprint source changed during read')
        return value
    except Exception:
        raise ValueError('original bootstrap blueprint authentication failed') from None
