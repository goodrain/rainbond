"""Keep header applicability limited to audited immutable image/package findings."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock

import php_header_vex as vex


def fixture(subject=None):
    subject = subject or vex.load_assessment()['subjects'][0]
    finding = {'VulnerabilityID': vex.load_assessment()['cves'][0], 'PkgName': 'linux-libc-dev',
               'InstalledVersion': subject['version'], 'PkgIdentifier': {'PURL': subject['package_purl']},
               'Severity': 'CRITICAL', 'FixedVersion': '', 'Status': 'affected'}
    report = {'SchemaVersion': 2, 'ArtifactName': subject['image'], 'ArtifactType': 'container_image',
              'Metadata': {'RepoDigests': [subject['image']], 'OS': {'Family': 'ubuntu', 'Name': '22.04'},
                           'ImageConfig': {'architecture': subject['architecture'], 'os': 'linux'}},
              'Results': [{'Target': 'image (ubuntu 22.04)', 'Class': 'os-pkgs', 'Type': 'ubuntu',
                           'Packages': [{'Name': 'linux-libc-dev', 'Version': subject['version'], 'Arch': subject['architecture'], 'Identifier': {'PURL': subject['package_purl']}}], 'Vulnerabilities': [finding]}]}
    return subject, report


class HeaderVexTests(unittest.TestCase):
    def test_real_trivy_package_version_and_release_form_the_audited_debian_version(self):
        actual = json.loads((Path(__file__).resolve().parent / 'fixtures/trivy-0.77-php-run-amd64-schema.json').read_text())
        row = actual['Results'][0]
        report = {key: actual[key] for key in ('SchemaVersion', 'ArtifactType', 'ArtifactName', 'Metadata')}
        report['Results'] = [{**{key: row[key] for key in ('Target', 'Class', 'Type')},
                              'Packages': row['HeaderPackages'], 'Vulnerabilities': [row['FirstHeaderFinding']]}]
        child = actual['child'].rsplit('@', 1)[-1]
        original = copy.deepcopy(report)
        result = vex.classify(actual['image'], 'amd64', report, resolved_child_digest=child)
        self.assertEqual(result['blocking'], [])
        self.assertEqual(result['dispositions'][0]['status'], 'not_affected')
        self.assertEqual(report, original)
        for field, value in (('Release', '204.215'), ('Epoch', 1), ('Epoch', '0'), ('Arch', 'arm64')):
            with self.subTest(field=field, value=value):
                wrong = copy.deepcopy(report)
                wrong['Results'][0]['Packages'][0][field] = value
                with self.assertRaises(ValueError):
                    vex.classify(actual['image'], 'amd64', wrong, resolved_child_digest=child)

    def test_real_trivy_dockerhub_digest_omits_only_the_default_registry(self):
        subject, report = fixture()
        child = subject['image'].split('@', 1)[0] + '@' + subject['child_digest']
        report['ArtifactName'] = child
        report['Metadata']['RepoDigests'] = [child.removeprefix('docker.io/')]
        result = vex.classify(subject['image'], 'amd64', report, resolved_child_digest=subject['child_digest'])
        self.assertEqual(result['blocking'], [])
        self.assertEqual(result['dispositions'][0]['status'], 'not_affected')
        for wrong in (child.replace('docker.io/', 'registry.example.invalid/'),
                      child.replace('paketobuildpacks/', 'wrong-namespace/'),
                      child.replace(subject['child_digest'], 'sha256:' + 'f' * 64)):
            with self.subTest(wrong=wrong):
                report['Metadata']['RepoDigests'] = [wrong]
                with self.assertRaises(ValueError):
                    vex.classify(subject['image'], 'amd64', report, resolved_child_digest=subject['child_digest'])
        self.assertEqual(vex.canonical_reference('localhost:5000/cnb/php:app@sha256:' + 'a' * 64),
                         'localhost:5000/cnb/php@sha256:' + 'a' * 64)

    def test_binding_diagnostic_exposes_only_image_identity_fields(self):
        subject, report = fixture()
        report['Metadata']['ImageConfig'].update(architecture='arm64', Env=['UNRELATED_IMAGE_ENV_MARKER'])
        report['Metadata']['ImageConfig']['config'] = {'Labels': {'unrelated': 'UNRELATED_LABEL_MARKER'}}
        with self.assertRaises(ValueError) as error:
            vex.classify(subject['image'], 'amd64', report, resolved_child_digest=subject['child_digest'])
        message = str(error.exception)
        self.assertIn('"architecture": "arm64"', message)
        self.assertIn('"expected_architecture": "amd64"', message)
        self.assertNotIn('UNRELATED_IMAGE_ENV_MARKER', message)
        self.assertNotIn('UNRELATED_LABEL_MARKER', message)

    def test_all_exact_subjects_classify_without_modifying_raw_evidence(self):
        data = vex.load_assessment()
        self.assertEqual(len(data['cves']), 668)
        self.assertEqual(len(set(data['cves'])), 668)
        for subject in data['subjects']:
            subject, report = fixture(subject); original = copy.deepcopy(report)
            result = vex.classify(subject['image'], subject['architecture'], report,
                                  resolved_child_digest=subject['child_digest'])
            self.assertEqual(report, original)
            self.assertEqual(result['raw_report'], original)
            self.assertEqual(result['blocking'], [])
            self.assertEqual(result['dispositions'][0]['status'], 'not_affected')
            self.assertEqual(result['dispositions'][0]['justification'], 'vulnerable_code_not_present')
            statement = result['vex']['statements'][0]
            self.assertEqual(statement['products'][0]['subcomponents'][0]['@id'], subject['package_purl'])
            self.assertIn(subject['child_digest'], statement['products'][0]['@id'])

    def test_new_cves_other_packages_versions_purls_and_go_findings_remain_blocking(self):
        subject, base = fixture()
        changes = [('VulnerabilityID', 'CVE-2099-123456'), ('PkgName', 'linux-image-generic'),
                   ('InstalledVersion', 'different'), ('PkgIdentifier', {}),
                   ('PkgIdentifier', {'PURL': subject['package_purl'].replace('amd64', 'arm64')})]
        for key, value in changes:
            report = copy.deepcopy(base);report['Results'][0]['Vulnerabilities'][0][key] = value
            with self.subTest(key=key, value=value):
                result = vex.classify(subject['image'], subject['architecture'], report, resolved_child_digest=subject['child_digest'])
                self.assertEqual(len(result['blocking']), 1)
                self.assertEqual(result['vex']['statements'], [])
        for field, value in [('Class', 'lang-pkgs'), ('Type', 'gobinary')]:
            report = copy.deepcopy(base);report['Results'][0][field] = value
            with self.assertRaises(ValueError):vex.classify(subject['image'], subject['architecture'], report, resolved_child_digest=subject['child_digest'])

    def test_wrong_child_or_unverified_derived_image_never_inherits(self):
        subject, report = fixture()
        result = vex.classify(subject['image'], 'amd64', report, resolved_child_digest='sha256:' + 'a' * 64)
        self.assertEqual(len(result['blocking']), 1)
        derived = 'docker.io/rainbond/php@sha256:' + 'a' * 64
        report['ArtifactName'] = derived;report['Metadata']['RepoDigests'] = [derived]
        for proof in (None, {}, {'base_image': subject['image'], 'verified': True}, subject):
            result = vex.classify(derived, 'amd64', report, resolved_child_digest='sha256:' + 'a' * 64, inheritance=proof)
            self.assertEqual(len(result['blocking']), 1)

    def test_raw_report_binding_and_previously_suppressed_findings_fail_closed(self):
        subject, base = fixture()
        for mutate in (lambda r: r['Metadata']['ImageConfig'].update(architecture='arm64'),
                       lambda r: r.update(ArtifactName='unrelated:latest'),
                       lambda r: r['Metadata'].update(RepoDigests=[]),
                       lambda r: r['Results'][0].update(ExperimentalModifiedFindings=[{}]),
                       lambda r: r['Results'][0]['Vulnerabilities'][0].pop('Severity')):
            report = copy.deepcopy(base);mutate(report)
            with self.assertRaises(ValueError):vex.classify(subject['image'], 'amd64', report, resolved_child_digest=subject['child_digest'])

    def test_inventory_reads_actual_package_headers_and_rejects_kernel_payload(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / 'rootfs.tar'
            def create(kernel=False, executable=False):
                files = {'var/lib/dpkg/status': b'Package: linux-libc-dev\nStatus: install ok installed\nSource: linux\nArchitecture: amd64\nVersion: 5.15.0-204.214\n\n',
                         'var/lib/dpkg/info/linux-libc-dev:amd64.list': b'/usr/include/linux/test.h\n',
                         'var/lib/dpkg/info/linux-libc-dev:amd64.md5sums': b'e3900a7e40e046614a07ad2abca0cbe8  usr/include/linux/test.h\n',
                         'usr/include/linux/test.h': b'header'}
                if kernel:files['lib/modules/6.8/kernel/module.ko'] = b'kernel-code'
                with tarfile.open(archive, 'w') as output:
                    for name, data in files.items():
                        member=tarfile.TarInfo(name);member.size=len(data);member.mode=0o755 if executable and name.endswith('.h') else 0o644
                        output.addfile(member, io.BytesIO(data))
            create(); inventory = vex.collect_inventory(archive, 'amd64')
            self.assertEqual(inventory['package_section']['Package'], 'linux-libc-dev')
            self.assertTrue(inventory['package_file_inventory_sha256'])
            for mode in ('kernel', 'executable'):
                create(kernel=mode == 'kernel', executable=mode == 'executable')
                with self.assertRaises(ValueError):vex.collect_inventory(archive, 'amd64')

    def test_derived_export_must_match_audited_bytes_and_is_bound_to_new_child(self):
        subject, report = fixture();derived='docker.io/rainbond/php@sha256:' + 'a' * 64
        inventory = {key: subject[key] for key in ('package_section', 'package_list_sha256', 'package_md5sums_sha256', 'package_file_inventory_sha256')}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(vex, 'resolve_child', return_value=('sha256:' + 'a' * 64, derived)), mock.patch.object(vex, 'checked'), mock.patch.object(vex, 'collect_inventory', return_value=inventory):
            proof = vex.attest_derived(derived, 'amd64', Path(folder) / 'evidence')
            report['ArtifactName']=derived;report['Metadata']['RepoDigests']=[derived]
            self.assertEqual(vex.classify(derived,'amd64',report,resolved_child_digest='sha256:'+'a'*64,inheritance=proof)['blocking'], [])
            self.assertEqual(len(vex.classify(derived,'amd64',report,resolved_child_digest='sha256:'+'b'*64,inheritance=proof)['blocking']), 1)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(vex,'resolve_child',return_value=('sha256:'+'a'*64,derived)),mock.patch.object(vex,'checked'),mock.patch.object(vex,'collect_inventory',return_value={**inventory,'package_file_inventory_sha256':'changed'}):
            with self.assertRaises(ValueError):vex.attest_derived(derived,'amd64',Path(folder)/'evidence')


    def test_all_668_findings_keep_raw_severity_and_any_additional_high_stays_blocking(self):
        subject, report = fixture()
        base = report['Results'][0]['Vulnerabilities'][0]
        report['Results'][0]['Vulnerabilities'] = [{**base, 'VulnerabilityID': cve} for cve in vex.load_assessment()['cves']]
        report['Results'][0]['Vulnerabilities'].append({**base, 'PkgName': 'github.com/blakesmith/ar', 'VulnerabilityID': 'GHSA-8r27-mm5g-38ww'})
        result = vex.classify(subject['image'], 'amd64', report, resolved_child_digest=subject['child_digest'])
        self.assertEqual(len(result['vex']['statements']), 668)
        self.assertEqual(len(result['blocking']), 1)
        self.assertEqual(result['raw_report'], report)
        self.assertTrue(all(d['original_severity'] == 'CRITICAL' for d in result['dispositions']))

    def test_scan_wrapper_retains_raw_bytes_and_uses_no_suppression_flags(self):
        subject, report = fixture();raw = json.dumps(report, indent=3) + '\n'
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(vex, 'resolve_child', return_value=(subject['child_digest'], subject['image'])), mock.patch.object(vex, 'checked', return_value=raw) as run:
            result = vex.scan_image('docker.io/aquasec/trivy:0.77.0@sha256:' + 'f'*64, subject['image'], 'amd64', Path(folder)/'scan')
            self.assertEqual((Path(folder)/'scan/trivy-raw.json').read_bytes(), raw.encode())
            command = run.call_args.args[0]
            self.assertNotIn('--ignore-unfixed', command)
            self.assertNotIn('--vex', command)
            self.assertNotIn('--ignore-status', command)
            self.assertEqual(command[command.index('--ignorefile')+1], '/dev/null')
            self.assertEqual(result['blocking'], [])
            self.assertTrue((Path(folder)/'scan/classification.json').is_file())
            self.assertTrue((Path(folder)/'scan/openvex.json').is_file())

    def test_assessment_tamper_and_cli_remaining_high_are_fail_closed(self):
        with mock.patch.object(Path, 'read_bytes', return_value=b'{"subjects":[]}'):
            with self.assertRaises(ValueError):vex.load_assessment()
        args = ['php_header_vex.py', '--scanner', 'scanner', '--image', 'image', '--architecture', 'amd64', '--output-dir', 'out']
        with mock.patch('sys.argv', args), mock.patch.object(vex, 'scan_image', return_value={'blocking':[{}]}):
            with self.assertRaises(SystemExit) as result:vex.main()
            self.assertEqual(result.exception.code, 1)


    def test_missing_os_inventory_and_header_identity_drift_fail_closed(self):
        subject, base = fixture()
        mutations = [lambda r:r.update(Results=[]), lambda r:r['Results'][0].pop('Packages'),
                     lambda r:r['Results'][0].update(Packages=[]),
                     lambda r:r['Results'][0].update(Packages=[{'Name':'libc6','Version':'2.35'}]),
                     lambda r:r['Results'][0]['Packages'][0].update(Version='5.15.0-new'),
                     lambda r:r['Results'][0]['Packages'][0].update(Arch='arm64'),
                     lambda r:r['Results'][0]['Packages'][0].update(Identifier={})]
        for mutate in mutations:
            report=copy.deepcopy(base);mutate(report)
            with self.subTest(report=report),self.assertRaises(ValueError):
                vex.classify(subject['image'],'amd64',report,resolved_child_digest=subject['child_digest'])


    def test_tagged_digest_reference_is_equivalent_only_for_the_same_repository_and_content(self):
        subject, report = fixture()
        tagged = subject['image'].replace('@', ':audited-tag@')
        report['ArtifactName'] = tagged
        self.assertEqual(vex.classify(tagged,'amd64',report,resolved_child_digest=subject['child_digest'])['blocking'], [])
        with self.assertRaises(ValueError):
            vex.classify(tagged.replace('paketobuildpacks','wrong-repository'),'amd64',report,resolved_child_digest=subject['child_digest'])
        with self.assertRaises(ValueError):
            vex.classify(tagged.replace(subject['image_digest'],'sha256:'+'a'*64),'amd64',report,resolved_child_digest=subject['child_digest'])
        self.assertEqual(vex.canonical_reference('127.0.0.1:12345/cnb/php:app@sha256:'+'a'*64),
                         '127.0.0.1:12345/cnb/php@sha256:'+'a'*64)


if __name__ == '__main__':unittest.main()
