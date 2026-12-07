"""Conservative software-profile comparison for the exact controlled fixture.

No CVE classification occurs here. A trusted caller must explicitly supply the
reviewed baseline bytes/hash and continue the original strict scanner gates.
All original SBOM bytes are required; summaries are never substituted for them.
"""
from __future__ import annotations

import copy
from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import uuid

ASSESSMENT_SHA256 = 'ba90b6414d37699d0c2e5ea7dc19ac45d956d929e4956401ecf564fc9a894570'
SOURCE_REVIEW_SHA256 = 'a597d20f414e0667ec4633a4037a8e4f0d0781241f91e03f5fa9e64b9be43e94'
NATIVE_REVIEW_SHA256 = '0f603527180b7900595eda5635c94ccdbfc29ad4072faf024ce98c2cb38ea1f4'
WHEEL_SHA256 = 'f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13'
FIXTURE_CONTENTS = {'workspace/requirements.txt': b'', 'workspace/app.py': b'print("cnb-smoke")\n', 'workspace/Procfile': b'web: python app.py\n'}
HEX = re.compile(r'[0-9a-f]{64}\Z')
CONFIG = re.compile(r'sha256:[0-9a-f]{64}\Z')
TIME = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})\Z')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()


def sha(body):
    return hashlib.sha256(body).hexdigest()


def read_regular(path, limit=8 * 1024**2):
    path = Path(path).absolute()
    if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file() or path.stat().st_size > limit:
        raise ValueError('bounded regular original evidence without symlink ancestors required')
    return path.read_bytes()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate SBOM JSON field')
        result[key] = value
    return result


def parse(body):
    return json.loads(body, object_pairs_hook=unique_object, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite JSON value')))


def generated_timestamp(value):
    if not isinstance(value, str) or not TIME.fullmatch(value):
        raise ValueError('unsupported generated timestamp; do not broaden canonicalization')
    datetime.fromisoformat(value.replace('Z', '+00:00'))
    return '<syft-generated-rfc3339>'


def uuid4(value):
    parsed = uuid.UUID(value)
    if str(parsed) != value or parsed.version != 4:
        raise ValueError('only exact Syft-generated UUID4 is volatile')
    return '<syft-generated-uuid4>'


def normalize_sbom(path, body):
    """Keep the entire JSON tree, modifying only source-proven volatile leaves."""
    value = parse(body)
    changed = []
    if path.endswith('/sbom.cdx.json'):
        if not isinstance(value, dict) or value.get('bomFormat') != 'CycloneDX' or not isinstance(value.get('specVersion'), str):
            raise ValueError('actual CycloneDX JSON schema identity required')
        if 'serialNumber' in value:
            serial = value['serialNumber']
            if not isinstance(serial, str) or not serial.startswith('urn:uuid:'):
                raise ValueError('unsupported document serial')
            value['serialNumber'] = 'urn:uuid:' + uuid4(serial[9:])
            changed.append('/serialNumber')
        if 'metadata' in value:
            if not isinstance(value['metadata'], dict):
                raise ValueError('CycloneDX metadata must remain an object')
            if 'timestamp' in value['metadata']:
                value['metadata']['timestamp'] = generated_timestamp(value['metadata']['timestamp'])
                changed.append('/metadata/timestamp')
    elif path.endswith('/sbom.spdx.json'):
        if not isinstance(value, dict) or value.get('spdxVersion') not in ('SPDX-2.2', 'SPDX-2.3') or not isinstance(value.get('creationInfo'), dict):
            raise ValueError('reviewed SPDX2 JSON schema identity required')
        namespace = value.get('documentNamespace')
        packit = path in ('layers/sbom/launch/paketo-buildpacks_cpython/cpython/sbom.spdx.json',
                          'layers/sbom/launch/paketo-buildpacks_pip-install/packages/sbom.spdx.json')
        if packit and isinstance(namespace, str) and namespace.startswith('https://paketo.io/packit/'):
            # Packit formatted_reader.go replaces Syft's random UUID with a
            # deterministic uuid.NewSHA1(NameSpaceURL, complete SPDX bytes), and
            # sets created to SOURCE_DATE_EPOCH or zero. Neither is ignored.
            suffix = namespace[-36:]
            parsed = uuid.UUID(suffix)
            if str(parsed) != suffix or parsed.version != 5 or value['creationInfo'].get('created') != '0001-01-01T00:00:00Z':
                raise ValueError('exact reproducible Packit SPDX namespace and zero date required')
        else:
            if 'created' in value['creationInfo']:
                value['creationInfo']['created'] = generated_timestamp(value['creationInfo']['created'])
                changed.append('/creationInfo/created')
            if not isinstance(namespace, str) or not namespace.startswith('https://anchore.com/') or len(namespace) < 37:
                raise ValueError('unsupported SPDX source namespace')
            # Official Syft concatenates the random UUID at the END. Keep the
            # complete tool/input/name prefix, which conveys source provenance.
            value['documentNamespace'] = namespace[:-36] + uuid4(namespace[-36:])
            changed.append('/documentNamespace#trailing-uuid4-only')
    elif path.endswith('/sbom.syft.json'):
        old_helper = (path == 'layers/sbom/launch/paketo-buildpacks_ca-certificates/helper/sbom.syft.json'
                      and isinstance(value, dict) and set(value) == {'Artifacts', 'Source', 'Descriptor', 'Schema'}
                      and isinstance(value.get('Artifacts'), list) and isinstance(value.get('Source'), dict)
                      and value.get('Descriptor') == {'Name': 'syft', 'Version': '0.32.0'}
                      and value.get('Schema') == {'Version': '1.1.0', 'URL': 'https://raw.githubusercontent.com/anchore/syft/main/schema/json/schema-1.1.0.json'})
        if not old_helper and (not isinstance(value, dict) or not isinstance(value.get('artifacts'), list)
                or not isinstance(value.get('artifactRelationships'), list) or not isinstance(value.get('source'), dict)
                or not isinstance(value.get('descriptor'), dict) or not isinstance(value.get('schema'), dict)):
            raise ValueError('actual full Syft JSON schema identity required')
        # Source, descriptor/configuration, file metadata and every relationship
        # remain byte-for-byte equivalent after ordinary JSON canonicalization.
    elif path == 'layers/sbom/launch/sbom.legacy.json':
        if not isinstance(value, list):
            raise ValueError('original legacy package list required')
    else:
        raise ValueError('unsupported original SBOM path; no fields may be guessed away')
    return canonical(value), changed


def fixture_contract():
    files = {name: {'sha256': sha(body), 'bytes': len(body)} for name, body in FIXTURE_CONTENTS.items()}
    return {'schema_version': 1, 'name': 'original-empty-requirements-python-v1', 'files': files,
            'files_sha256': sha(canonical(files)), 'no_extra_workspace_files': True, 'no_workspace_links': True}


def components(body):
    result = []
    def walk(value, pointer):
        if isinstance(value, dict):
            if str(value.get('name', '')).lower() == 'setuptools':
                result.append({'json_pointer': pointer, 'component': value})
            for key, child in value.items():
                walk(child, pointer + '/' + key.replace('~', '~0').replace('/', '~1'))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, pointer + '/' + str(index))
    walk(parse(body), '')
    return result


def profile(physical, evidence_dir, require_fixture=True):
    if (not isinstance(physical, dict) or physical.get('schema_version') != 1 or physical.get('qualified') is not True
            or physical.get('rootfs_census_complete') is not True or physical.get('container_started') is not False
            or physical.get('architecture') not in ('amd64', 'arm64') or not CONFIG.fullmatch(str(physical.get('config_digest', '')))
            or physical.get('official_wheel_sha256') != WHEEL_SHA256):
        raise ValueError('complete actual native physical evidence required')
    if require_fixture and physical.get('fixture_evidence') != fixture_contract():
        raise ValueError('only the exact original three-file fixture with no workspace extras/links is controlled')
    projection = copy.deepcopy({k: v for k, v in physical.items() if k not in ('image', 'config_digest', 'raw_scan', 'fixture_evidence')})
    rows = physical.get('sbom_files')
    total = physical.get('rootfs_regular_bytes')
    if not isinstance(rows, list) or not rows or type(total) is not int or total < 0:
        raise ValueError('complete original SBOM list and rootfs byte census required')
    normalized, receipts, seen = [], [], set()
    for row in rows:
        if not isinstance(row, dict) or set(('path', 'sha256', 'bytes', 'evidence_file', 'setuptools_components')) - row.keys():
            raise ValueError('original SBOM receipt is incomplete')
        name, digest, size = row['path'], row['sha256'], row['bytes']
        if (not isinstance(name, str) or str(PurePosixPath(name)) != name or not name.startswith('layers/sbom/launch/')
                or '..' in PurePosixPath(name).parts or name in seen or not isinstance(digest, str) or not HEX.fullmatch(digest)
                or type(size) is not int or not 0 <= size <= 8 * 1024**2 or row['evidence_file'] != 'original-bytes/' + digest):
            raise ValueError('unsafe, duplicate or inconsistent original SBOM receipt')
        seen.add(name)
        body = read_regular(Path(evidence_dir) / row['evidence_file'])
        if len(body) != size or sha(body) != digest:
            raise ValueError('actual original SBOM bytes differ from physical receipt')
        if components(body) != row['setuptools_components']:
            raise ValueError('full SBOM package components differ from the physical collector summary')
        normalized_body, leaves = normalize_sbom(name, body)
        replacement = copy.deepcopy({k: v for k, v in row.items() if k not in ('sha256', 'bytes', 'evidence_file')})
        replacement['canonical_sha256'] = sha(normalized_body)
        replacement['canonical_bytes'] = len(normalized_body)
        normalized.append(replacement)
        total += len(normalized_body) - size
        receipts.append({'path': name, 'original_sha256': digest, 'original_bytes': size,
                         'canonical_sha256': sha(normalized_body), 'canonical_bytes': len(normalized_body), 'normalized_leaves': leaves})
    if total < 0:
        raise ValueError('rootfs byte census is inconsistent with SBOM receipts')
    projection['sbom_files'] = normalized
    projection['rootfs_regular_bytes'] = total
    return {'software_profile': projection, 'software_profile_sha256': sha(canonical(projection)), 'sbom_receipts': receipts}


def create_baseline(physical, evidence_dir, assessment_path):
    body = read_regular(assessment_path)
    if sha(body) != ASSESSMENT_SHA256:
        raise ValueError('original exact two-config assessment required for baseline creation')
    assessment = parse(body)
    subject = assessment['subjects'].get(physical.get('config_digest'))
    old_projection = {k: v for k, v in physical.items() if k not in ('image', 'config_digest', 'raw_scan', 'fixture_evidence')}
    if (not isinstance(subject, dict) or subject.get('architecture') != physical.get('architecture')
            or sha(canonical(old_projection)) != subject['physical_projection_sha256']):
        raise ValueError('baseline must originate in the exact independently reviewed native physical proof')
    result = profile(physical, evidence_dir, require_fixture=False)
    return {'schema_version': 1, 'test_only': True, 'profile_policy': 'syft-generated-leaves-v1',
            'source_review_sha256': SOURCE_REVIEW_SHA256, 'native_review_sha256': NATIVE_REVIEW_SHA256,
            'original_assessment_sha256': ASSESSMENT_SHA256, 'reviewed_config_digest': physical['config_digest'],
            'architecture': physical['architecture'], 'fixture_contract': fixture_contract(), **result}


def validate(physical, evidence_dir, baseline_path, baseline_sha256):
    if not isinstance(baseline_sha256, str) or not HEX.fullmatch(baseline_sha256):
        raise ValueError('explicit trusted reviewed baseline hash required')
    body = read_regular(baseline_path)
    if sha(body) != baseline_sha256:
        raise ValueError('reviewed baseline bytes changed')
    baseline = parse(body)
    if (baseline.get('schema_version') != 1 or baseline.get('test_only') is not True
            or baseline.get('profile_policy') != 'syft-generated-leaves-v1'
            or baseline.get('source_review_sha256') != SOURCE_REVIEW_SHA256
            or baseline.get('native_review_sha256') != NATIVE_REVIEW_SHA256
            or baseline.get('original_assessment_sha256') != ASSESSMENT_SHA256
            or baseline.get('fixture_contract') != fixture_contract()
            or baseline.get('architecture') != physical.get('architecture')):
        raise ValueError('only the reviewed same-native-architecture controlled profile is assessed')
    result = profile(physical, evidence_dir, require_fixture=True)
    if (sha(canonical(baseline.get('software_profile'))) != baseline.get('software_profile_sha256')
            or result['software_profile_sha256'] != baseline['software_profile_sha256']):
        raise ValueError('physical source, RECORD, package copies, code census, provenance or SBOM software semantics changed')
    return {'schema_version': 1, 'controlled_profile_match': True, 'config_digest': physical['config_digest'],
            'architecture': physical['architecture'], 'baseline_sha256': baseline_sha256,
            'software_profile_sha256': result['software_profile_sha256'], 'fixture_contract_sha256': sha(canonical(fixture_contract())),
            'sbom_receipts': result['sbom_receipts']}
