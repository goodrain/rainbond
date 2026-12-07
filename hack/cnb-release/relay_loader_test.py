"""Closed production source graph and digest-named bootstrap, using real merged C bytes."""
import ast
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import namespace
import relay
import relay_transport
import release
import ssh_transfer

EXPECTED=('namespace','inventory','buildkit_proof','oci_archive','server_oci','registry_metadata',
          'remote_storage','remote_storage_ranges','server_archive','server_fixed_archive','server_staged',
          'server_resources','previous_ready','phase_log','server_driver','server_images','server_metadata',
          'client_config','relay_server')
EXTRA=('artifact_handoff.py','artifact_receive.py','artifact_upload.py',
       'remote_storage_ranges.py','server_fixed_archive.py','server_staged.py')


@contextmanager
def registered_preparers():
    """Exercise the exact final policy A must adopt; never edit A's release source."""
    required=tuple(release.PREPARER_FILES)+tuple(n for n in EXTRA if n not in release.PREPARER_FILES)
    with patch.object(release,'PREPARER_FILES',required):yield


class LoaderGraphTests(unittest.TestCase):
    def test_exact_production_order_covers_actual_imports_and_fixed_helper_registration(self):
        self.assertEqual(relay_transport.MODULES,EXPECTED)
        self.assertEqual(relay_transport.SOURCE_FILES,tuple(n+'.py'for n in EXPECTED))
        positions={name:index for index,name in enumerate(EXPECTED)}
        for name in EXPECTED:
            tree=ast.parse((release.HERE/(name+'.py')).read_bytes())
            for node in tree.body:
                imports=[alias.name for alias in node.names]if isinstance(node,ast.Import)else[node.module]if isinstance(node,ast.ImportFrom)else[]
                for dependency in imports:
                    if dependency in positions:self.assertLess(positions[dependency],positions[name],name+' requires '+dependency)
        self.assertLess(positions['server_fixed_archive'],positions['server_staged'],'SHA-file helper lookup is a real deferred dependency')

    def test_source_bundle_contains_only_all_exact_code_and_declared_public_inputs(self):
        with tempfile.TemporaryDirectory() as folder,registered_preparers():
            work=Path(folder).resolve();manifest=work/'input';manifest.write_bytes(b'{"public":"manifest"}\n')
            previous=work/'previous';previous.write_bytes(b'public previous proof')
            metadata=work/'metadata';metadata.write_bytes(b'public image metadata')
            lock=dict(preparer_sha256=release.preparer_hashes())
            codes,plan,checksum,bundle,rows=relay.source_bundle(lock,manifest,work,(previous,),(('blobs/sha256/public',metadata),))
            self.assertEqual(set(codes),set(EXPECTED));self.assertEqual(namespace.sha(plan),checksum)
            expected={namespace.sha(release.HERE/(name+'.py'))for name in EXPECTED}|{namespace.sha(p)for p in(manifest,previous,metadata)}
            self.assertEqual({p.name for p in bundle.iterdir()},expected)
            prepared=ssh_transfer.prepare_plan(plan,checksum,bundle)
            self.assertEqual({p['sha256']for p in prepared},expected)
            self.assertEqual(len(rows),1)

    def test_missing_or_wrong_new_module_pin_rejects_before_creating_bundle(self):
        for mutation in('missing','wrong'):
            with self.subTest(mutation=mutation),tempfile.TemporaryDirectory() as folder,registered_preparers():
                work=Path(folder).resolve();manifest=work/'input';manifest.write_bytes(b'public manifest')
                mapping=release.preparer_hashes()
                if mutation=='missing':del mapping['remote_storage_ranges.py']
                else:mapping['server_staged.py']='0'*64
                with self.assertRaises(ValueError):relay.source_bundle(dict(preparer_sha256=mapping),manifest,work)
                self.assertFalse((work/'bootstrap').exists())

    def test_unrelated_file_and_symlink_target_are_not_bootstrapped(self):
        for mutation in('extra','symlink'):
            with self.subTest(mutation=mutation),tempfile.TemporaryDirectory() as folder,registered_preparers():
                work=Path(folder).resolve();bundle=work/'bootstrap';bundle.mkdir(mode=0o700)
                manifest=work/'input';manifest.write_bytes(b'public manifest');outside=work/'outside';outside.write_bytes(b'preserve')
                if mutation=='extra':(bundle/'unrelated').write_bytes(b'not a source input')
                else:(bundle/namespace.sha(release.HERE/'namespace.py')).symlink_to(outside)
                with self.assertRaises(ValueError):relay.source_bundle(dict(preparer_sha256=release.preparer_hashes()),manifest,work)
                self.assertEqual(outside.read_bytes(),b'preserve')

    def test_session_rejects_incomplete_code_set_before_authentication(self):
        codes={name:namespace.sha(release.HERE/(name+'.py'))for name in EXPECTED};del codes['server_staged']
        with patch.object(ssh_transfer,'connection') as connection,self.assertRaises(ValueError):
            relay_transport.Session(release.HERE,codes,{}, {})
        connection.assert_not_called()

if __name__=='__main__':unittest.main()
