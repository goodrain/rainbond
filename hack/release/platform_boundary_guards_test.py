"""Peer-reported pure-data boundaries; no permissions or candidate code are executed."""
import copy
import io
import json
from pathlib import Path
import tempfile
import tarfile
import unittest
import zipfile

import platform_console_security as console
import platform_scan_evidence as e


class PeerBoundaryTests(unittest.TestCase):
    def fixture(self,family):
        data=json.loads(Path(__file__).with_name('fixtures').joinpath('console-mode-boundaries.json').read_text())
        return copy.deepcopy(data['families'][family])

    def test_reviewed_util_and_ncurses_metadata_baselines_remain_accepted(self):
        for family in('util','ncurses'):
            value=self.fixture(family);installed=value['installed']
            console.source_inputs(family,installed['build'],installed,value['scope'],'arm64')

    # capability_id: rainbond.release.console-os-permission-carrier-guards
    def test_util_final_mode_uid_gid_must_match_baseline_and_installed_row(self):
        for name,key,bad in [('libmount.so.1.1.0','uid',123),('nsenter','mode',0o4755),('unshare','gid',123)]:
            value=self.fixture('util');installed=value['installed']
            row=next(r for r in installed['repaired_files']if Path(r['path']).name==name)
            actual=next(r for r in value['scope']['complete_rootfs_inventory']if r['path']==row['resolved_path'].lstrip('/'))
            actual['export'][key]=bad
            with self.subTest(name=name,key=key),self.assertRaises(ValueError):
                console.source_inputs('util',installed['build'],installed,value['scope'],'arm64')

    def test_ncurses_final_metadata_cannot_differ_from_after_and_original(self):
        for key,bad in [('uid',123),('mode',0o4755),('gid',123)]:
            value=self.fixture('ncurses');installed=value['installed'];path=installed['repaired_file']['after']['resolved_path'].lstrip('/')
            next(r for r in value['scope']['complete_rootfs_inventory']if r['path']==path)['export'][key]=bad
            with self.subTest(key=key),self.assertRaises(ValueError):
                console.source_inputs('ncurses',installed['build'],installed,value['scope'],'arm64')

    def test_sqlite_repaired_final_permissions_are_checked_independently(self):
        from platform_console_security_test import ConsoleEvidenceTests
        helper=ConsoleEvidenceTests();helper.setUp()
        try:
            scope,_,native,_=helper.complete_sqlite_receipt();record=native['build_records']['sqlite'];installed=scope['installer_provenance']['sqlite']['value']
            console.source_inputs('sqlite',record,installed,scope,'arm64')
            path=installed['repaired_distro_files'][0]['path'].lstrip('/')
            for key,bad in [('uid',123),('mode',0o4755),('gid',123)]:
                changed=copy.deepcopy(scope);next(r for r in changed['complete_rootfs_inventory']if r['path']==path)['export'][key]=bad
                with self.subTest(key=key),self.assertRaises(ValueError):console.source_inputs('sqlite',record,installed,changed,'arm64')
        finally:helper.doCleanups()

    def test_only_reviewed_sqlite_manpage_cleanup_is_an_allowed_missing_payload(self):
        from platform_console_security_test import ConsoleEvidenceTests
        helper=ConsoleEvidenceTests();helper.setUp()
        try:
            scope,_,native,_=helper.complete_sqlite_receipt();record=native['build_records']['sqlite'];installed=scope['installer_provenance']['sqlite']['value']
            doc={'sha256':e.sha(b'reviewed ordinary documentation'),'size':31,'mode':0o644}
            record['build']['payload_files']['share/man/man1/sqlite3.1']=doc
            installed['build']=copy.deepcopy(record['build'])
            console.source_inputs('sqlite',record,installed,scope,'arm64')
            for missing in ('include/sqlite3.h','share/man/man1/unreviewed.1','lib/libsqlite3.so.fixture','bin/sqlite3'):
                r=copy.deepcopy(record);i=copy.deepcopy(installed);view=copy.deepcopy(scope)
                if missing not in r['build']['payload_files']:r['build']['payload_files'][missing]=doc
                view['complete_rootfs_inventory']=[row for row in view['complete_rootfs_inventory']if row['path']!='usr/local/'+missing]
                i['build']=copy.deepcopy(r['build'])
                with self.subTest(missing=missing),self.assertRaises(ValueError):console.source_inputs('sqlite',r,i,view,'arm64')
        finally:helper.doCleanups()

    def test_renamed_archive_is_discovered_by_outer_magic_and_cannot_clear_perl(self):
        from platform_console_security_test import ConsoleEvidenceTests,SUBJECT
        helper=ConsoleEvidenceTests();helper.setUp()
        try:
            out=io.BytesIO()
            with zipfile.ZipFile(out,'w',compression=zipfile.ZIP_DEFLATED)as archive:
                archive.writestr('renamed-module.txt',b"package Archive::Tar; our $VERSION='3.02'; sub _read_tar { return }\n")
            status=b'Package: perl-base\nSource: perl\nVersion: 5.40.1-6+deb13u1\nArchitecture: arm64\nStatus: install ok installed\n'
            _,metadata,scope=helper.fixture({'var/lib/dpkg/status':status,'usr/bin/mount':b'fixture text','usr/bin/umount':b'fixture text',
                                           'opt/renamed-carrier.payload':out.getvalue()})
            self.assertEqual(len(scope['all_shipped_archives_and_packed_payloads']),1)
            members=scope['all_shipped_archives_and_packed_payloads'][0]['members']
            self.assertTrue(any('Archive_Tar_package'in r.get('feature_ids',[])for r in members))
            native={'build_records':{},'build_outputs':{},'physical':{'scope':scope},'runtime':{'components':{'CVE-2026-9538':{
                'rootfs_census_sha256':console.physical_projection(scope),'provider_files':{},'effective_INC_source':{'paths':['/usr/share/perl/5.40.1']}}}}}
            raw=helper.raw('CVE-2026-9538');raw['Results'][0]['Vulnerabilities'][0].update(PkgName='perl-base',SrcName='perl',InstalledVersion='5.40.1-6+deb13u1')
            digest=e.sha(e.canonical(raw));result=console.inspect_candidate(SUBJECT,scope,metadata,[(raw,digest)],native)
            self.assertEqual(result['decisions'][0]['decision'],'unknown')
            self.assertTrue(console.remaining_problems(raw,digest,e.problems(raw),result))
        finally:helper.doCleanups()

    def test_renamed_malformed_or_unsupported_carriers_remain_incomplete(self):
        from platform_console_security_test import ConsoleEvidenceTests
        for body in (b'PK\x03\x04broken zip',b"7z\xbc\xaf\x27\x1cunsupported"):
            helper=ConsoleEvidenceTests();helper.setUp()
            try:
                _,_,scope=helper.fixture({'opt/renamed.payload':body})
                self.assertEqual(len(scope['all_shipped_archives_and_packed_payloads']),1)
                self.assertFalse(scope['collection_complete'])
                self.assertTrue(scope['unexamined_archive_payloads'])
            finally:helper.doCleanups()

    def test_outer_and_nested_ustar_magic_are_inspected_without_suffixes(self):
        from platform_console_security_test import ConsoleEvidenceTests
        out=io.BytesIO();body=b'package Archive::Tar; sub _read_tar { return }\n'
        with tarfile.open(fileobj=out,mode='w',format=tarfile.USTAR_FORMAT)as archive:
            member=tarfile.TarInfo('module.payload');member.size=len(body);archive.addfile(member,io.BytesIO(body))
        for container in('outer','nested'):
            helper=ConsoleEvidenceTests();helper.setUp()
            try:
                data=out.getvalue()
                if container=='nested':
                    encoded=io.BytesIO()
                    with zipfile.ZipFile(encoded,'w')as archive:archive.writestr('inner.payload',data)
                    data=encoded.getvalue()
                _,_,scope=helper.fixture({'opt/archive.payload':data})
                self.assertEqual(len(scope['all_shipped_archives_and_packed_payloads']),1)
                members=scope['all_shipped_archives_and_packed_payloads'][0]['members']
                self.assertTrue(any('Archive_Tar_package'in row.get('feature_ids',[])for row in members))
            finally:helper.doCleanups()


if __name__=='__main__':unittest.main()
