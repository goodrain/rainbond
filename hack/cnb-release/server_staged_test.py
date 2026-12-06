import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import server_archive
import server_oci
from server_oci_test import fixture
import server_staged as staged

class StagedTests(unittest.TestCase):
    def test_budget_counts_seed_import_then_release_then_readback(self):
        b=staged.budget(100,110,120,10,20,reserve=30)
        self.assertEqual(b['seed_import'],240)
        self.assertEqual(b['private_prepare'],170)
        self.assertEqual(b['pack'],120+20+30)
        self.assertEqual(b['publish'],310)
        self.assertEqual(b['initial_required'],310)
        for bad in (-1,True,'1'):
            with self.assertRaises(ValueError):staged.budget(bad,1,1,1,1)
    def prepare(self,root):
        namespace=root/'namespace';namespace.mkdir(mode=0o700)
        task=namespace/'task';task.mkdir(mode=0o700)
        full,manifest,blobs,kinds=fixture(root)
        meta=task/'metadata';shutil.copytree(full,meta);meta.chmod(0o700)
        cas=task/'cas';(cas/'blobs/sha256').mkdir(parents=True);cas.chmod(0o700)
        for digest in blobs:shutil.move(str(meta/'blobs/sha256'/digest[7:]),str(cas/'blobs/sha256'/digest[7:]))
        return namespace,task,meta,cas,manifest,blobs
    def test_private_move_preserves_shared_cache_and_exact_fixed_archive_bytes(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as d:
            root=Path(d);ns,task,meta,cas,m,blobs=self.prepare(root)
            shared=ns/'shared';shutil.copytree(cas,shared);before={p.name:p.read_bytes()for p in(shared/'blobs/sha256').iterdir()}
            expected=task/'expected.tar.gz';server_oci.assemble(meta,m['images'],m['image_architectures'],shared,task/'normal',expected)
            with server_archive.pack_lock(ns):r=staged.assemble(meta,m['images'],m['image_architectures'],cas,task/'assembly',task/'actual.tar.gz',namespace=ns,reserve_bytes=1024**3)
            self.assertEqual(expected.read_bytes(),(task/'actual.tar.gz').read_bytes())
            self.assertEqual(r['archive_helper_sha256'],server_oci.HELPER_SHA)
            self.assertEqual(before,{p.name:p.read_bytes()for p in(shared/'blobs/sha256').iterdir()})
            self.assertEqual(list((cas/'blobs/sha256').iterdir()),[])
    def test_low_space_rejected_before_consuming_private_files(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as d:
            ns,task,meta,cas,m,blobs=self.prepare(Path(d))
            with server_archive.pack_lock(ns),patch.object(staged.shutil,'disk_usage',return_value=SimpleNamespace(free=1)):
                with self.assertRaises(ValueError):staged.assemble(meta,m['images'],m['image_architectures'],cas,task/'assembly',task/'out.tar.gz',namespace=ns)
            self.assertEqual(len(list((cas/'blobs/sha256').iterdir())),len(blobs))
            self.assertFalse((task/'assembly').exists())
    def test_requires_lease_and_private_sibling_cas(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as d:
            ns,task,meta,cas,m,_=self.prepare(Path(d))
            with self.assertRaises(Exception):staged.assemble(meta,m['images'],m['image_architectures'],cas,task/'assembly',task/'out.tar.gz',namespace=ns)
            external=ns/'shared';shutil.copytree(cas,external)
            with server_archive.pack_lock(ns),self.assertRaises(ValueError):staged.assemble(meta,m['images'],m['image_architectures'],external,task/'assembly',task/'out.tar.gz',namespace=ns)
    def test_hardlinks_and_corruption_rejected_before_move(self):
        import os
        for case in ('hardlink','corrupt'):
            with self.subTest(case=case),tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as d:
                ns,task,meta,cas,m,blobs=self.prepare(Path(d));p=next((cas/'blobs/sha256').iterdir())
                if case=='hardlink':os.link(p,task/'alias')
                else:p.write_bytes(b'wrong')
                with server_archive.pack_lock(ns),self.assertRaises(ValueError):staged.assemble(meta,m['images'],m['image_architectures'],cas,task/'assembly',task/'out.tar.gz',namespace=ns)
                self.assertEqual(len(list((cas/'blobs/sha256').iterdir())),len(blobs))
    def test_pack_failure_restores_unconsumed_blobs_for_retry(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as d:
            ns,task,meta,cas,m,blobs=self.prepare(Path(d))
            helper=staged.fixed_helper()
            with server_archive.pack_lock(ns),patch.object(staged,'fixed_helper',return_value=helper),patch.object(helper,'write_archive',side_effect=OSError('disk')):
                with self.assertRaises(OSError):staged.assemble(meta,m['images'],m['image_architectures'],cas,task/'assembly',task/'out.tar.gz',namespace=ns)
            self.assertEqual(len(list((cas/'blobs/sha256').iterdir())),len(blobs));self.assertFalse((task/'assembly').exists())


class LoaderTests(unittest.TestCase):
    def test_fixed_original_helper_loads_from_fingerprinted_cas_module_path(self):
        import sys
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as d:
            path=Path(d)/server_oci.HELPER_SHA
            source=Path(sys.modules['server_fixed_archive'].__file__)if 'server_fixed_archive'in sys.modules else Path(staged.__file__).with_name('server_fixed_archive.py')
            path.write_bytes(source.read_bytes())
            with patch.dict(sys.modules,{'server_fixed_archive':SimpleNamespace(__file__=str(path))}):
                helper=staged.fixed_helper();self.assertTrue(callable(helper.write_archive));self.assertEqual(helper.sha(path),server_oci.HELPER_SHA)
            path.write_bytes(b'wrong helper')
            with patch.dict(sys.modules,{'server_fixed_archive':SimpleNamespace(__file__=str(path))}),self.assertRaises(ValueError):staged.fixed_helper()

class LeaseFailureTests(unittest.TestCase):
    def test_phase_failure_keeps_specific_reason_and_releases_common_lease(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())as d:
            ns=Path(d);ns.chmod(0o700)
            with self.assertRaisesRegex(ValueError,'public phase fixture'):
                with server_archive.pack_lock(ns):raise ValueError('public phase fixture')
            with server_archive.pack_lock(ns):server_archive._held_lock(ns)

if __name__=='__main__':unittest.main()
