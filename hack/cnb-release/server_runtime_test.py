"""Behavior boundaries used by the Python 3.8 server dependency chain."""
import hashlib,tempfile,typing,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import inventory,buildkit_proof

class ServerRuntimeTests(unittest.TestCase):
    def test_uri_removes_exactly_one_prefix_and_rejects_double_slash_escape(self):
        self.assertEqual(inventory._uri('https://public.example/sdk/one.tgz').path,'/sdk/one.tgz')
        self.assertEqual(inventory._uri('https://public.example/sdk/',prefix=True).path,'/sdk/')
        with self.assertRaises(ValueError):inventory._uri('https://public.example//sdk/one.tgz')
    def test_resolved_paths_reject_sibling_prefix_and_symbolic_link_escape(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve()/'repo';root.mkdir();sibling=root.with_name('repo-extra');sibling.mkdir();outside=sibling/'config.toml';outside.write_bytes(b'public fixture')
            parser=SimpleNamespace(load=lambda stream:stream.read())
            with patch.dict('sys.modules',{'tomllib':parser}):
                with self.assertRaises(ValueError):inventory._load_toml(outside,root)
                target=root/'config.toml';target.write_bytes(b'fixed metadata');self.assertEqual(inventory._load_toml(target,root),b'fixed metadata')
                target.unlink();target.symlink_to(outside)
                with self.assertRaises(ValueError):inventory._load_toml(target,root)
            (root/'linked').symlink_to(sibling,target_is_directory=True)
            with self.assertRaises(ValueError):inventory._safe_local(root,'linked/archive.tgz')
            with self.assertRaises(ValueError):inventory._safe_local(root,'../repo-extra/archive.tgz')
            self.assertEqual(inventory._safe_local(root,'good/archive.tgz'),root/'good/archive.tgz')
    def test_runtime_type_hints_are_evaluable_and_tomee_flavor_is_unchanged(self):
        self.assertIn('roots',typing.get_type_hints(inventory.inspect_roots))
        path='tomee/tomee-10.0.1/apache-tomee-10.0.1-plus.tar.gz'
        row={'id':'tomee-plus','version':'10.0.1','uri':'https://downloads.apache.org/'+path,'path':path,'sha256':'a'*64}
        self.assertEqual(inventory._apache_archive(row),'https://archive.apache.org/dist/'+path)
    def test_worker_hashes_preserve_exact_source_bytes_and_parent_link_rejection(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();expected={}
            for name in buildkit_proof.WORKER_FILES:
                path=root/name;path.parent.mkdir(parents=True,exist_ok=True);body=('fixed source '+name).encode();path.write_bytes(body);expected[name]=hashlib.sha256(body).hexdigest()
            self.assertEqual(buildkit_proof.source_hashes(root),expected)
            outside=root/'builder-other';outside.mkdir();target=root/'builder/buildkit';file=target/'command.go';file.unlink();target.rmdir();(outside/'command.go').write_bytes(b'outside');target.symlink_to(outside,target_is_directory=True)
            with self.assertRaises(ValueError):buildkit_proof.source_hashes(root)

if __name__=='__main__':unittest.main()
