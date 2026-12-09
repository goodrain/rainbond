import copy
import json
from pathlib import Path
import unittest

import console_curl_evidence as curl
import platform_console_security as console
import platform_scan_evidence as e


class CurlReceiptTests(unittest.TestCase):
    # capability_id: rainbond.release.console-curl-signed-package-evidence
    def test_only_two_exact_advisories_and_the_reviewed_package_pins_are_in_scope(self):
        self.assertEqual(curl.CVES,{'CVE-2026-12064','CVE-2026-8458'})
        policy=json.loads(Path(curl.__file__).with_name('console-curl-package-policy.json').read_text())['lock_policy']
        self.assertEqual(policy['group'],'curl');self.assertEqual(policy['suite'],'trixie-backports')
        for arch in('amd64','arm64'):
            selected=[p for p in policy['packages'][arch]if p['Package']in('curl','libcurl4t64')]
            self.assertEqual(len(selected),2)
            self.assertTrue(all(p['Version']=='8.23.0-2~bpo13+1'for p in selected))
            self.assertTrue(all(len(p['SHA256'])==64 and int(p['Size'])>0 for p in selected))

    def test_version_string_and_in_image_provenance_without_independent_bytes_never_qualify(self):
        installed={'client_library_version':'libcurl/8.23.0 OpenSSL/3','CLI':{'version':'curl 8.23.0'}}
        with self.assertRaises((KeyError,ValueError)):curl.validate({},installed,{},'arm64')

    def test_metadata_refresh_preserves_policy_but_new_version_or_deb_bytes_does_not(self):
        policy=json.loads(Path(curl.__file__).with_name('console-curl-package-policy.json').read_text())['lock_policy']
        lock=copy.deepcopy(policy);lock.update(metadata_sha256='a'*64,inrelease_sha256='a'*64)
        for index in lock['indexes'].values():index.update(sha256='b'*64,size=123)
        self.assertEqual(curl.invariant(lock),policy)
        lock['packages']['arm64'][0]['SHA256']='0'*64
        self.assertNotEqual(curl.invariant(lock),policy)

    def test_exact_raw_curl_rows_remain_blocking_when_receipts_are_missing(self):
        for advisory in curl.CVES:
            raw={'SchemaVersion':2,'Results':[{'Target':'Debian','Class':'os-pkgs','Type':'debian','Vulnerabilities':[
                 {'VulnerabilityID':advisory,'PkgName':'curl','InstalledVersion':'8.23.0-2~bpo13+1','Severity':'HIGH'}]}]}
            rows=console.raw_rows(raw,'f'*64)
            self.assertEqual(len(rows),1);self.assertTrue(e.problems(raw))
            unknown={'decisions':[{**rows[0],'decision':'unknown'}]}
            self.assertEqual(console.remaining_problems(raw,'f'*64,e.problems(raw),unknown),e.problems(raw))


if __name__=='__main__':unittest.main()
