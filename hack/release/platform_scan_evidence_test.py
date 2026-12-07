import io
import base64
import csv
import hashlib
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
import platform_scan_evidence as evidence


def archive(entries):
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode='w')as tf:
        for name,body,kind,target in entries:
            row=tarfile.TarInfo(name);row.mode=0o644
            if kind=='file':row.size=len(body);tf.addfile(row,io.BytesIO(body))
            else:row.type=tarfile.SYMTYPE;row.linkname=target;tf.addfile(row)
    return stream.getvalue()


def record(site,dist,paths):
    with (dist/'RECORD').open('w',newline='')as stream:
        writer=csv.writer(stream)
        for path in paths:
            body=path.read_bytes();digest=base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b'=').decode()
            writer.writerow([str(path.relative_to(site)),'sha256='+digest,str(len(body))])
        writer.writerow([str((dist/'RECORD').relative_to(site)),'',''])


class EvidenceTests(unittest.TestCase):
    def raw(self,findings=None):
        return {'SchemaVersion':2,'ArtifactType':'container_image','Metadata':{'ImageID':'sha256:'+'a'*64,'ImageConfig':{'os':'linux','architecture':'amd64'}},
            'Results':[{'Target':'alpine','Class':'os-pkgs','Type':'alpine','Packages':[{'Name':'openssl','Version':'3.3.7-r0'}],'Vulnerabilities':findings or[]}]}

    # capability_id: rainbond.release.platform-runtime-security
    def test_raw_subject_arch_high_critical_and_modified_findings_fail_closed(self):
        raw=self.raw();evidence.image_raw(json.dumps(raw).encode(),'sha256:'+'a'*64,'amd64')
        with self.assertRaises(ValueError):evidence.image_raw(json.dumps(raw).encode(),'sha256:'+'b'*64,'amd64')
        with self.assertRaises(ValueError):evidence.image_raw(json.dumps(raw).encode(),'sha256:'+'a'*64,'arm64')
        for severity in ('HIGH','CRITICAL','UNKNOWN'):self.assertTrue(evidence.problems(self.raw([{'VulnerabilityID':'CVE-fixture','Severity':severity}])))
        raw['Results'][0]['ModifiedFindings']=[{'VulnerabilityID':'CVE-fixture'}];self.assertTrue(evidence.problems(raw))

    def test_private_code_or_credential_values_are_not_exportable_raw(self):
        for raw in ({'CodeLines':['private fixture code']},{'Config':{'Env':['CROSS_REPO_RELEASE_TOKEN=fixture-value']}},{'SourceCode':'private fixture'},
                    {'Config':{'Env':['DATABASE_URL=mysql://$DB_USER:$DB_PASSWORD@db.invalid/app']}},
                    {'download':'https://example.invalid/raw?token=$API_TOKEN'},
                    {'download':'https://example.invalid/raw?accessToken=$ACCESS_TOKEN'},
                    {'Config':{'Env':['DATABASE_URL=//${DB_USER}:${DB_PASSWORD}@db.invalid/app']}},
                    {'value':'https%3A%2F%2F%24DB_USER%3A%24DB_PASSWORD%40example.invalid'}):
            with self.assertRaises(ValueError):evidence.exportable(raw)
        evidence.exportable({'Config':{'Env':['PATH=/usr/bin','RAINBOND_ERROR_REPORTING_DSN=']}})

    def test_merged_rootfs_checks_paths_whiteouts_and_preserves_safe_link_semantics(self):
        with tempfile.TemporaryDirectory()as folder:
            root=Path(folder);tar=root/'root.tar';tar.write_bytes(archive([('lib/value',b'library','file',''),('value',b'','link','/lib/value')]))
            result=evidence.materialize(tar,root/'fs');self.assertEqual((root/'fs/value').read_bytes(),b'library');self.assertTrue(result['tree_sha256'])
        for name,target in [('../escape',''),('.wh.removed',''),('link','../../escape')]:
            with self.subTest(name=name),tempfile.TemporaryDirectory()as folder:
                root=Path(folder);tar=root/'root.tar';tar.write_bytes(archive([(name,b'x','link'if target else'file',target)]))
                with self.assertRaises(ValueError):evidence.materialize(tar,root/'fs')

    def test_actual_python_metadata_and_code_version_must_agree(self):
        with tempfile.TemporaryDirectory()as folder:
            root=Path(folder);site=root/'venv/lib/python3.11/site-packages';dist=site/'Django-5.2.20.dist-info';dist.mkdir(parents=True);(dist/'METADATA').write_text('Name: Django\nVersion: 5.2.20\n')
            code=site/'django';code.mkdir();(code/'__init__.py').write_text("VERSION=(5,2,3,'final',0)\n")
            record(site,dist,[dist/'METADATA',code/'__init__.py'])
            with self.assertRaises(ValueError):evidence.python_packages(root)
            (code/'__init__.py').write_text("VERSION=(5,2,20,'final',0)\n");record(site,dist,[dist/'METADATA',code/'__init__.py']);self.assertEqual(evidence.python_packages(root)[0]['version'],'5.2.20')

    def test_record_detects_nonversion_code_tamper_unlisted_code_and_path_escape(self):
        with tempfile.TemporaryDirectory()as folder:
            root=Path(folder);site=root/'site-packages';dist=site/'requests-2.34.2.dist-info';dist.mkdir(parents=True);(dist/'METADATA').write_text('Name: requests\nVersion: 2.34.2\n')
            code=site/'requests';code.mkdir();version=code/'__version__.py';version.write_text("__version__='2.34.2'\n");session=code/'sessions.py';session.write_text('def session(): return 1\n')
            record(site,dist,[dist/'METADATA',version,session]);self.assertEqual(evidence.python_packages(root)[0]['record_files_checked'],4)
            session.write_text('def session(): return 2\n')
            with self.assertRaises(ValueError):evidence.python_packages(root)
            session.write_text('def session(): return 1\n');extra=code/'unlisted.py';extra.write_text('injected=True\n')
            with self.assertRaises(ValueError):evidence.python_packages(root)
            extra.unlink()
            with (dist/'RECORD').open('a')as stream:stream.write('../../../../escape.py,sha256=not-a-hash,1\n')
            with self.assertRaises(ValueError):evidence.python_packages(root)

    def test_go_buildinfo_uses_effective_replacements_and_requires_scanner_coverage(self):
        text='fixture: go1.27.4\n\tpath\tgithub.com/goodrain/rainbond/cmd/api\n\tdep\tgithub.com/containerd/containerd\tv1.7.0\th1:original\n\t=>\tgithub.com/containerd/containerd\tv1.5.18\th1:effective\n\tbuild\tGOOS=linux\n\tbuild\tGOARCH=amd64\n'
        result=evidence.go_info(text);self.assertIn(('github.com/containerd/containerd','1.5.18'),{(x['name'],x['version'])for x in result['packages']})
        raw={'SchemaVersion':2,'Results':[{'Type':'gobinary','Class':'lang-pkgs','Packages':[{'Name':'stdlib','Version':'v1.27.4'},{'Name':'github.com/containerd/containerd','Version':'v1.5.18'}]}]}
        evidence.go_coverage(result,raw);raw['Results'][0]['Packages'].pop()
        with self.assertRaises(ValueError):evidence.go_coverage(result,raw)

    def test_eosl_and_missing_physical_language_inventory_are_coverage_failures(self):
        raw=self.raw();raw['Metadata']['OS']={'EOSL':True};self.assertTrue(evidence.problems(raw))
        with self.assertRaises(ValueError):evidence.python_coverage([{'name':'certifi','version':'2023.05.07'}],raw)

    def test_physical_os_and_node_inventory_cannot_be_replaced_by_empty_scanner_output(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);db=root/'lib/apk/db';db.mkdir(parents=True);(db/'installed').write_text('P:openssl\nV:3.3.7-r0\n\n')
            node=root/'app/node_modules/example';node.mkdir(parents=True);(node/'package.json').write_text('{"name":"example","version":"1.0.0"}')
            self.assertEqual(evidence.os_packages(root),[{'name':'openssl','version':'3.3.7-r0'}])
            empty={'SchemaVersion':2,'Results':[]}
            with self.assertRaises(ValueError):evidence.os_coverage(evidence.os_packages(root),empty)
            with self.assertRaises(ValueError):evidence.node_coverage(evidence.node_packages(root),empty)


class RecordCleanupTests(unittest.TestCase):
    def fixture(self,root,site_path='app/ui/py_venv/lib/python3.11/site-packages'):
        site=root/site_path;dist=site/'fixture-1.0.dist-info';dist.mkdir(parents=True)
        metadata=dist/'METADATA';metadata.write_text('Name: fixture\nVersion: 1.0\n')
        package=site/'fixture';package.mkdir();runtime=package/'runtime.py';runtime.write_text('VALUE=1\n')
        native=package/'runtime.so';native.write_bytes(b'native fixture')
        tests=package/'tests';tests.mkdir();test=tests/'test_runtime.py';test.write_text('TEST=1\n')
        record(site,dist,[metadata,runtime,native,test])
        return site,dist,runtime,native,test

    def append(self,dist,name,expected='',size=''):
        with (dist/'RECORD').open('a',newline='')as stream:csv.writer(stream).writerow([name,expected,size])

    def test_reviewed_cleanup_accepts_missing_generated_pyc_and_exact_tests_files(self):
        with tempfile.TemporaryDirectory()as folder:
            root=Path(folder);site,dist,runtime,native,test=self.fixture(root)
            self.append(dist,'fixture/__pycache__/runtime.cpython-311.pyc')
            self.append(dist,'fixture/tests/__pycache__/test_runtime.cpython-311.pyc')
            test.unlink()
            result=evidence.python_packages(root)[0]
            self.assertEqual(result['record_cleanup_removed_count'],3)
            self.assertEqual(result['record_files_present'],4)
            self.assertTrue(evidence.SHA256.fullmatch(result['record_cleanup_removed_sha256']))

    def test_missing_payload_or_nearby_test_names_still_fail(self):
        for name in ('runtime.py','runtime.so','test/runtime.py','tests_data/runtime.py','tests.py'):
            with self.subTest(name=name),tempfile.TemporaryDirectory()as folder:
                root=Path(folder);site,dist,runtime,native,test=self.fixture(root)
                target=runtime.parent/name;target.parent.mkdir(exist_ok=True)
                target.write_bytes(b'payload');record(site,dist,[dist/'METADATA',runtime,native,test,target])if target not in(runtime,native)else record(site,dist,[dist/'METADATA',runtime,native,test])
                target.unlink()
                with self.assertRaises(ValueError):evidence.python_packages(root)

    def test_cleanup_scope_is_exact_and_missing_pyc_needs_verified_source(self):
        for site_path,name in [('site-packages','fixture/tests/test_runtime.py'),('site-packages','fixture/__pycache__/runtime.cpython-311.pyc'),
                               ('app/ui/py_venv/lib/python3.11/site-packages','fixture/__pycache__/unknown.cpython-311.pyc')]:
            with self.subTest(site=site_path,name=name),tempfile.TemporaryDirectory()as folder:
                root=Path(folder);site,dist,runtime,native,test=self.fixture(root,site_path)
                if name.endswith('test_runtime.py'):test.unlink()
                else:self.append(dist,name)
                with self.assertRaises(ValueError):evidence.python_packages(root)

    def test_existing_test_payload_still_requires_original_hash_and_size(self):
        for change in ('hash','size'):
            with self.subTest(change=change),tempfile.TemporaryDirectory()as folder:
                root=Path(folder);site,dist,runtime,native,test=self.fixture(root)
                test.write_bytes(b'TEST=2\n'if change=='hash'else b'TEST=200\n')
                with self.assertRaises(ValueError):evidence.python_packages(root)

    def test_missing_cleanup_rows_reject_duplicates_bad_hashes_and_dangling_links(self):
        for change in ('duplicate','weak-hash','bad-digest','unhashed-payload','dangling-link','escape'):
            with self.subTest(change=change),tempfile.TemporaryDirectory()as folder:
                root=Path(folder);site,dist,runtime,native,test=self.fixture(root);test.unlink()
                if change=='duplicate':self.append(dist,'fixture/tests/../tests/test_runtime.py','sha256=anything','1')
                elif change=='weak-hash':self.append(dist,'fixture/tests/removed.py','md5=anything','1')
                elif change=='bad-digest':self.append(dist,'fixture/tests/removed.py','sha256=anything','1')
                elif change=='unhashed-payload':self.append(dist,'fixture/tests/removed.py')
                elif change=='dangling-link':test.symlink_to('missing.py')
                else:self.append(dist,'../../../../../../../../outside/tests/removed.py','sha256=anything','1')
                with self.assertRaises(ValueError):evidence.python_packages(root)

    def test_vendored_record_is_metadata_owned_by_the_verified_installed_wheel(self):
        for change in ('none','payload','metadata','inner-record','unlisted','missing-runtime'):
            with self.subTest(change=change),tempfile.TemporaryDirectory()as folder:
                root=Path(folder);site,dist,runtime,native,test=self.fixture(root)
                vendor=site/'fixture/_vendor';inner=vendor/'vendored-2.0.dist-info';inner.mkdir(parents=True)
                metadata=inner/'METADATA';metadata.write_text('Name: vendored\nVersion: 2.0\n')
                code=vendor/'vendored.py';code.write_text('VALUE=2\n')
                (inner/'RECORD').write_text('vendored/__pycache__/old.cpython-312.pyc,,\n../../../bin/wheel,sha256=historical,10\n')
                record(site,dist,[dist/'METADATA',runtime,native,test,metadata,inner/'RECORD',code])
                if change=='payload':code.write_text('VALUE=3\n')
                elif change=='metadata':metadata.write_text('Name: vendored\nVersion: 3.0\n')
                elif change=='inner-record':(inner/'RECORD').write_text('changed historical metadata\n')
                elif change=='unlisted':(vendor/'injected.py').write_text('VALUE=4\n')
                elif change=='missing-runtime':code.unlink()
                if change=='none':self.assertEqual({r['name']for r in evidence.python_packages(root)},{'fixture','vendored'})
                else:
                    with self.assertRaises(ValueError):evidence.python_packages(root)


if __name__=='__main__':unittest.main()
