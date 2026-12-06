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

import noble_header_vex as vex
import php_header_vex as php_vex


def fixture(subject=None):
    subject = subject or vex.load_assessment()['subjects'][0]
    finding = {'VulnerabilityID': vex.load_assessment()['cves'][0], 'PkgName': 'linux-libc-dev',
               'InstalledVersion': subject['version'], 'PkgIdentifier': {'PURL': subject['package_purl']},
               'Severity': 'CRITICAL', 'FixedVersion': '', 'Status': 'affected'}
    report = {'SchemaVersion': 2, 'ArtifactName': subject['image'], 'ArtifactType': 'container_image',
              'Metadata': {'RepoDigests': [subject['image']], 'OS': {'Family': 'ubuntu', 'Name': '24.04'},
                           'ImageConfig': {'architecture': subject['architecture'], 'os': 'linux'}},
              'Results': [{'Target': 'image (ubuntu 24.04)', 'Class': 'os-pkgs', 'Type': 'ubuntu',
                           'Packages': [{'Name': 'linux-libc-dev', 'Version': subject['version'], 'Arch': subject['architecture'], 'Identifier': {'PURL': subject['package_purl']}}], 'Vulnerabilities': [finding]}]}
    return subject, report


class HeaderVexTests(unittest.TestCase):
    def test_trivy_version_and_release_form_the_exact_audited_noble_version(self):
        subject, report = fixture()
        package = report['Results'][0]['Packages'][0]
        package['Version'], package['Release'] = '6.8.0', '151.151'
        original = copy.deepcopy(report)
        result = vex.classify(subject['image'], 'amd64', report, resolved_child_digest=subject['child_digest'])
        self.assertEqual(result['blocking'], [])
        self.assertEqual(report, original)
        for field, value in (('Release', '151.152'), ('Epoch', 1), ('Epoch', '0'), ('Arch', 'arm64')):
            with self.subTest(field=field, value=value):
                wrong = copy.deepcopy(report); wrong['Results'][0]['Packages'][0][field] = value
                with self.assertRaises(ValueError):
                    vex.classify(subject['image'], 'amd64', wrong, resolved_child_digest=subject['child_digest'])

    def test_noble_and_jammy_profiles_never_accept_each_others_os_package_subject(self):
        subject, report = fixture()
        with self.assertRaises(ValueError):
            php_vex.classify(subject['image'], 'amd64', report, resolved_child_digest=subject['child_digest'])
        php_subject = php_vex.load_assessment()['subjects'][0]
        _, wrong = fixture(php_subject)
        wrong['Metadata']['OS'] = {'Family': 'ubuntu', 'Name': '22.04'}
        with self.assertRaises(ValueError):
            vex.classify(php_subject['image'], 'amd64', wrong, resolved_child_digest=php_subject['child_digest'])
        self.assertEqual(len(php_vex.load_assessment()['cves']), 705)
        self.assertEqual(len(vex.load_assessment()['cves']), 395)
        self.assertNotEqual(php_vex.ASSESSMENT_SHA256, vex.ASSESSMENT_SHA256)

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
        self.assertEqual(len(data['cves']), 395)
        self.assertEqual(len(set(data['cves'])), 395)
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
                files = {'var/lib/dpkg/status': b'Package: linux-libc-dev\nStatus: install ok installed\nSource: linux\nArchitecture: amd64\nVersion: 6.8.0-151.151\n\n',
                         'var/lib/dpkg/info/linux-libc-dev:amd64.list': b'/usr/include/linux/test.h\n',
                         'var/lib/dpkg/info/linux-libc-dev:amd64.md5sums': hashlib.md5(b'header').hexdigest().encode() + b'  usr/include/linux/test.h\n',
                         'usr/include/linux/test.h': b'header', 'etc/os-release': b'ID=ubuntu\nVERSION_ID="24.04"\n'}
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

    def test_noble_inventory_rejects_bad_missing_checksum_os_and_code_even_with_matching_md5(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / 'rootfs.tar'
            def create(mode):
                header = b'\x7fELFimplementation' if mode == 'ELF' else b'!<arch>implementation' if mode == 'archive' else b'header'
                md5 = '0' * 32 if mode == 'bad-md5' else hashlib.md5(header).hexdigest()
                files = {'var/lib/dpkg/status': b'Package: linux-libc-dev\nStatus: install ok installed\nSource: linux\nArchitecture: amd64\nVersion: 6.8.0-151.151\n\n',
                         'var/lib/dpkg/info/linux-libc-dev:amd64.list': b'/usr/include/linux/test.h\n',
                         'var/lib/dpkg/info/linux-libc-dev:amd64.md5sums': (md5 + '  usr/include/linux/test.h\n').encode(),
                         'usr/include/linux/test.h': header,
                         'etc/os-release': b'ID=ubuntu\nVERSION_ID="22.04"\n' if mode == 'Jammy' else b'ID=ubuntu\nVERSION_ID="24.04"\n'}
                if mode == 'missing':files.pop('usr/include/linux/test.h')
                with tarfile.open(archive, 'w') as output:
                    for name, data in files.items():
                        member = tarfile.TarInfo(name); member.size = len(data); member.mode = 0o644
                        output.addfile(member, io.BytesIO(data))
            for mode in ('bad-md5', 'missing', 'Jammy', 'ELF', 'archive'):
                with self.subTest(mode=mode):
                    create(mode)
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


    def test_all_395_findings_keep_raw_severity_and_any_additional_high_stays_blocking(self):
        subject, report = fixture()
        base = report['Results'][0]['Vulnerabilities'][0]
        report['Results'][0]['Vulnerabilities'] = [{**base, 'VulnerabilityID': cve} for cve in vex.load_assessment()['cves']]
        report['Results'][0]['Vulnerabilities'].append({**base, 'PkgName': 'github.com/blakesmith/ar', 'VulnerabilityID': 'GHSA-8r27-mm5g-38ww'})
        result = vex.classify(subject['image'], 'amd64', report, resolved_child_digest=subject['child_digest'])
        self.assertEqual(len(result['vex']['statements']), 395)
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
        args = ['noble_header_vex.py', '--scanner', 'scanner', '--image', 'image', '--architecture', 'amd64', '--output-dir', 'out']
        with mock.patch('sys.argv', args), mock.patch.object(vex, 'scan_image', return_value={'blocking':[{}]}):
            with self.assertRaises(SystemExit) as result:vex.main()
            self.assertEqual(result.exception.code, 1)


    def test_missing_os_inventory_and_header_identity_drift_fail_closed(self):
        subject, base = fixture()
        mutations = [lambda r:r.update(Results=[]), lambda r:r['Results'][0].pop('Packages'),
                     lambda r:r['Results'][0].update(Packages=[]),
                     lambda r:r['Results'][0].update(Packages=[{'Name':'libc6','Version':'2.35'}]),
                     lambda r:r['Results'][0]['Packages'][0].update(Version='6.8.0-new'),
                     lambda r:r['Results'][0]['Packages'][0].update(Arch='arm64'),
                     lambda r:r['Results'][0]['Packages'][0].update(Identifier={})]
        for mutate in mutations:
            report=copy.deepcopy(base);mutate(report)
            with self.subTest(report=report),self.assertRaises(ValueError):
                vex.classify(subject['image'],'amd64',report,resolved_child_digest=subject['child_digest'])


    def test_tagged_digest_reference_is_equivalent_only_for_the_same_repository_and_content(self):
        subject, report = fixture()
        tagged = vex.canonical_reference(subject['image']).replace('@', ':audited-tag@')
        report['ArtifactName'] = tagged
        self.assertEqual(vex.classify(tagged,'amd64',report,resolved_child_digest=subject['child_digest'])['blocking'], [])
        with self.assertRaises(ValueError):
            vex.classify(tagged.replace('paketobuildpacks','wrong-repository'),'amd64',report,resolved_child_digest=subject['child_digest'])
        with self.assertRaises(ValueError):
            vex.classify(tagged.replace(subject['image_digest'],'sha256:'+'a'*64),'amd64',report,resolved_child_digest=subject['child_digest'])
        self.assertEqual(vex.canonical_reference('127.0.0.1:12345/cnb/php:app@sha256:'+'a'*64),
                         '127.0.0.1:12345/cnb/php@sha256:'+'a'*64)




class SupplementalHeaderReviewTests(unittest.TestCase):
    def test_only_reviewed_added_records_keep_their_own_primary_commit_and_original_sha(self):
        data = vex.load_assessment()
        self.assertEqual(set(data['cna_records']), set(data['cves']))
        self.assertEqual(data['original_cna_source_commit'], 'd089350b7f8d690c5a57763a8f589028802cec4d')
        self.assertEqual(set(data['cna_source_commits']), {'d089350b7f8d690c5a57763a8f589028802cec4d', '4ee8bb7f4b522eace3d7dccd55ccef0e84bcb2e6'})
        groups = {commit: 0 for commit in data['cna_source_commits']}
        added = {}
        for cve, record in data['cna_records'].items():
            self.assertIn(record['source_commit'], groups)
            self.assertEqual(record['state'], 'PUBLISHED')
            self.assertRegex(record['record_sha256'], r'^[a-f0-9]{64}$')
            self.assertIn('/' + record['source_commit'] + '/', record['source_url'])
            self.assertTrue(record['source_url'].endswith('/' + cve + '.json'))
            groups[record['source_commit']] += 1
            if record['source_commit'] == '4ee8bb7f4b522eace3d7dccd55ccef0e84bcb2e6':
                added[cve] = {key: record[key] for key in ('record_sha256', 'program_files')}
        self.assertEqual(groups, {'d089350b7f8d690c5a57763a8f589028802cec4d': 353, '4ee8bb7f4b522eace3d7dccd55ccef0e84bcb2e6': 42})
        self.assertEqual(hashlib.sha256(vex._canonical(added)).hexdigest(), '031ac9282984d072f7ffe1af8710e202d9514e54a0b849d7288631e5cffe1301')
        self.assertEqual(data['reviewed_supplement']['assessment_sha256'], 'a4326d7800f2c735076816dbcd39c04e7f12d42afd38639929ee005467f3664f')
        self.assertEqual(data['evidence_files']['supplementary/assessment.json'], 'a4326d7800f2c735076816dbcd39c04e7f12d42afd38639929ee005467f3664f')
        self.assertEqual(data['evidence_manifest_sha256'], hashlib.sha256(vex._canonical(data['evidence_files'])).hexdigest())

    def test_new_review_keeps_original_subjects_and_every_package_fingerprint(self):
        self.assertEqual(hashlib.sha256(vex._canonical(vex.load_assessment()['subjects'])).hexdigest(), 'ed5ae70dcd65f27a309f87f1fa1770d3958213842fea6a7c823dc7f7ab4e8ae9')

    def test_newly_reviewed_exact_cve_is_classified_without_changing_any_raw_finding(self):
        for subject in vex.load_assessment()['subjects']:
            subject, report = fixture(subject)
            report['Results'][0]['Vulnerabilities'][0]['VulnerabilityID'] = 'CVE-2026-139801'
            original = copy.deepcopy(report)
            result = vex.classify(subject['image'], subject['architecture'], report, resolved_child_digest=subject['child_digest'])
            self.assertEqual(result['blocking'], [])
            self.assertEqual(result['dispositions'][0]['original_severity'], 'CRITICAL')
            self.assertEqual(result['dispositions'][0]['status'], 'not_affected')
            self.assertEqual(result['raw_report'], original)
            self.assertEqual(report, original)

    def test_reviewed_cve_other_package_or_future_high_still_blocks(self):
        subject, report = fixture()
        finding = report['Results'][0]['Vulnerabilities'][0]
        finding['VulnerabilityID'] = 'CVE-2026-139801'
        for key, value in (('VulnerabilityID', 'CVE-2099-123456'), ('PkgName', 'linux-image-generic'),
                           ('InstalledVersion', 'unreviewed'), ('PkgIdentifier', {'PURL': subject['package_purl'].replace('amd64', 'arm64')})):
            with self.subTest(key=key):
                wrong = copy.deepcopy(report); wrong['Results'][0]['Vulnerabilities'][0][key] = value
                result = vex.classify(subject['image'], subject['architecture'], wrong, resolved_child_digest=subject['child_digest'])
                self.assertEqual(len(result['blocking']), 1)
                self.assertEqual(result['vex']['statements'], [])
        report['Results'][0]['Vulnerabilities'] = []
        report['Results'].append({'Target': 'unit-go-binary', 'Class': 'lang-pkgs', 'Type': 'gobinary',
                                  'Vulnerabilities': [{**finding, 'PkgName': 'stdlib'}]})
        result = vex.classify(subject['image'], subject['architecture'], report, resolved_child_digest=subject['child_digest'])
        self.assertEqual(len(result['blocking']), 1)
        self.assertEqual(result['vex']['statements'], [])


if __name__ == '__main__':unittest.main()
