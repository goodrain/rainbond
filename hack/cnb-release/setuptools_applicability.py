"""One reviewed partial-vendor CVE disposition; never alter the original scanner bytes."""
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

ASSESSMENT_SHA256 = 'ba90b6414d37699d0c2e5ea7dc19ac45d956d929e4956401ecf564fc9a894570'
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')


def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
def sha(data): return hashlib.sha256(data).hexdigest()


def load_assessment(path):
    path = Path(path)
    if path.is_symlink() or sha(path.read_bytes()) != ASSESSMENT_SHA256:
        raise ValueError('exact reviewed single-CVE assessment bytes required')
    value = json.loads(path.read_bytes())
    if value.get('vulnerability') != 'CVE-2025-47273' or value.get('component') != 'pkg:pypi/setuptools@70.3.0' or value.get('test_only') is not True:
        raise ValueError('this assessment is limited to its one reviewed partial vendor component')
    return value


def classify(raw_report_path, physical, assessment_path):
    data = load_assessment(assessment_path)
    raw_path = Path(raw_report_path)
    if raw_path.is_symlink(): raise ValueError('original raw scanner report must be a regular unlinked file')
    raw_bytes = raw_path.read_bytes(); raw = json.loads(raw_bytes)
    config = physical.get('config_digest'); architecture = physical.get('architecture')
    subject = data['subjects'].get(config)
    if (not isinstance(subject, dict) or subject.get('architecture') != architecture
            or physical.get('schema_version') != 1 or physical.get('qualified') is not True
            or physical.get('rootfs_census_complete') is not True or physical.get('container_started') is not False
            or physical.get('official_wheel_sha256') != data['official_pip_wheel_sha256']
            or physical.get('raw_scan', {}).get('sha256') != sha(raw_bytes)):
        raise ValueError('only the actual independently reviewed native config and current complete physical evidence are assessed')
    projection = {key: value for key, value in physical.items() if key not in ('image', 'config_digest', 'raw_scan')}
    if sha(canonical(projection)) != subject['physical_projection_sha256']:
        raise ValueError('installed sources, RECORD/BOM, archives, main distribution or complete code census changed')
    metadata = raw.get('Metadata', {})
    if (raw.get('SchemaVersion') != 2 or raw.get('ArtifactType') != 'container_image'
            or metadata.get('ImageID') != config or metadata.get('ImageConfig', {}).get('architecture') != architecture
            or metadata.get('ImageConfig', {}).get('os') != 'linux' or not isinstance(raw.get('Results'), list) or not raw['Results']):
        raise ValueError('raw scanner report does not bind the same actual native image config')
    dispositions = []; blocking = []
    for ri, entry in enumerate(raw['Results']):
        if not isinstance(entry, dict) or entry.get('ExperimentalModifiedFindings'):
            raise ValueError('only original unmodified raw vulnerability results are assessed')
        findings = entry.get('Vulnerabilities', [])
        if not isinstance(findings, list): raise ValueError('raw vulnerability list required')
        for fi, finding in enumerate(findings):
            if finding.get('Severity') not in ('UNKNOWN','LOW','MEDIUM','HIGH','CRITICAL'):
                raise ValueError('original severity is required')
            if finding['Severity'] not in ('HIGH','CRITICAL'): continue
            purl = finding.get('PkgIdentifier') or {}
            eligible = (entry.get('Class') == 'lang-pkgs' and entry.get('Type') == 'python-pkg'
                        and finding.get('VulnerabilityID') == data['vulnerability'] and finding.get('PkgName') == 'setuptools'
                        and finding.get('InstalledVersion') == '70.3.0' and finding.get('PkgPath') is None
                        and purl.get('PURL') == data['component'] and purl.get('BOMRef') == data['component'])
            if eligible:
                dispositions.append({'result_index':ri,'finding_index':fi,'vulnerability':data['vulnerability'],
                                     'status':'not_affected','justification':data['justification'],'original_severity':finding['Severity'],
                                     'assessment_sha256':ASSESSMENT_SHA256,'physical_projection_sha256':subject['physical_projection_sha256'],
                                     'config_digest':config,'architecture':architecture,'component':data['component']})
            else:
                blocking.append({'result_index':ri,'finding_index':fi,'finding':copy.deepcopy(finding)})
    if raw_path.read_bytes() != raw_bytes: raise ValueError('original raw scanner bytes changed')
    timestamp = datetime.now(timezone.utc).isoformat()
    vex = {'@context':'https://openvex.dev/ns/v0.2.0','@id':'urn:sha256:'+sha((config+sha(raw_bytes)+ASSESSMENT_SHA256).encode()),
           'author':'Rainbond CNB release automation','timestamp':timestamp,'version':1,
           'statements':[{'vulnerability':{'name':data['vulnerability']},'products':[{'@id':'urn:'+config,'subcomponents':[{'@id':data['component']}]}],
                          'status':'not_affected','justification':'vulnerable_code_not_present','timestamp':timestamp,
                          'impact_statement':'Exact reviewed pip partial-vendor sources omit setuptools.package_index; all other physical distribution copies and fixed test-wheel provenance match the independent complete code census. This does not assess other images, components or CVEs.'}] if dispositions else []}
    return {'schema_version':1,'test_only':True,'config_digest':config,'architecture':architecture,'assessment_sha256':ASSESSMENT_SHA256,
            'raw_file_sha256':sha(raw_bytes),'raw_report':raw,'dispositions':dispositions,'blocking':blocking,'vex':vex}
