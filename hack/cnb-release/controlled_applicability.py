"""Bind the one reviewed partial-vendor disposition to its exact controlled fixture.

This is an explicit test-only caller. The static image assessment remains
unchanged. Full physical software profiles are validated before considering any
finding, and original scanner bytes/severity are retained.
"""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path

import controlled_profile
import setuptools_applicability as static


def classify(raw_report_path, physical, assessment_path, baseline_path,
             baseline_sha256, evidence_dir):
    data = static.load_assessment(assessment_path)
    binding = controlled_profile.validate(physical, evidence_dir, baseline_path, baseline_sha256)
    raw_path = Path(raw_report_path)
    if raw_path.is_symlink():
        raise ValueError('unlinked original scanner report required')
    body = raw_path.read_bytes()
    raw = json.loads(body)
    config, architecture = physical['config_digest'], physical['architecture']
    metadata = raw.get('Metadata', {})
    if (not static.DIGEST.fullmatch(config) or physical['raw_scan']['sha256'] != static.sha(body)
            or raw.get('SchemaVersion') != 2 or raw.get('ArtifactType') != 'container_image'
            or metadata.get('ImageID') != config
            or metadata.get('ImageConfig', {}).get('architecture') != architecture
            or metadata.get('ImageConfig', {}).get('os') != 'linux'
            or not isinstance(raw.get('Results'), list) or not raw['Results']):
        raise ValueError('original raw scanner report must bind the same actual native config')
    dispositions, blocking = [], []
    for ri, entry in enumerate(raw['Results']):
        if not isinstance(entry, dict) or entry.get('ExperimentalModifiedFindings'):
            raise ValueError('only original unmodified scanner findings are assessed')
        findings = entry.get('Vulnerabilities', [])
        if not isinstance(findings, list):
            raise ValueError('original vulnerability list required')
        for fi, finding in enumerate(findings):
            if finding.get('Severity') not in ('UNKNOWN', 'LOW', 'MEDIUM', 'HIGH', 'CRITICAL'):
                raise ValueError('original severity is required')
            if finding['Severity'] not in ('HIGH', 'CRITICAL'):
                continue
            identity = finding.get('PkgIdentifier') or {}
            eligible = (entry.get('Class') == 'lang-pkgs' and entry.get('Type') == 'python-pkg'
                        and finding.get('VulnerabilityID') == data['vulnerability']
                        and finding.get('PkgName') == 'setuptools'
                        and finding.get('InstalledVersion') == '70.3.0'
                        and finding.get('PkgPath') is None
                        and identity.get('PURL') == data['component']
                        and identity.get('BOMRef') == data['component'])
            if eligible:
                dispositions.append({'result_index': ri, 'finding_index': fi,
                                     'vulnerability': data['vulnerability'], 'status': 'not_affected',
                                     'justification': data['justification'],
                                     'original_severity': finding['Severity']})
            else:
                blocking.append({'result_index': ri, 'finding_index': fi,
                                 'finding': copy.deepcopy(finding)})
    if len(dispositions) != 1:
        raise ValueError('exactly one reviewed partial-vendor finding is required')
    if raw_path.read_bytes() != body:
        raise ValueError('original scanner bytes changed')
    sidecar = {'vulnerability': data['vulnerability'], 'config_digest': config,
               'architecture': architecture, 'raw_file_sha256': static.sha(body),
               'physical_evidence_sha256': static.sha(static.canonical(physical)),
               'assessment_sha256': static.ASSESSMENT_SHA256,
               'profile_sha256': baseline_sha256, 'status': 'not_affected',
               'justification': 'vulnerable_code_not_present'}
    timestamp = datetime.now(timezone.utc).isoformat()
    vex = {'@context': 'https://openvex.dev/ns/v0.2.0',
           '@id': 'urn:sha256:' + static.sha(static.canonical(sidecar)),
           'author': 'Rainbond CNB test runtime verification', 'timestamp': timestamp, 'version': 1,
           'statements': [{'vulnerability': {'name': data['vulnerability']},
                           'products': [{'@id': 'urn:' + config,
                                         'subcomponents': [{'@id': data['component']}]}],
                           'status': 'not_affected', 'justification': 'vulnerable_code_not_present',
                           'timestamp': timestamp,
                           'impact_statement': 'Only this actual immutable controlled-fixture image matches the independently reviewed complete physical software profile. Exact installed pip, RECORD, partial vendor, every setuptools distribution and fixed test archive remain bound. Other images, copies and vulnerabilities are not assessed.'}]}
    return {'schema_version': 1, 'test_only': True, 'raw_report': raw,
            'raw_file_sha256': static.sha(body), 'config_digest': config,
            'architecture': architecture, 'dispositions': dispositions,
            'blocking': blocking, 'applicability': sidecar,
            'applicability_sha256': static.sha(static.canonical(sidecar)),
            'physical_binding': binding, 'vex': vex}
