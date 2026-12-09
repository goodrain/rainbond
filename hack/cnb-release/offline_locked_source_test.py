import hashlib,io,tempfile,unittest
from pathlib import Path
import offline_locked_source as source


class LockedSourceTests(unittest.TestCase):
    def test_new_caller_can_restore_old_exact_bytes_without_rewriting_source_or_lock(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);current=root/'current';current.mkdir();old=b'original preparer bytes\n';new=b'new checked caller bytes\n'
            (current/'ssh_auth.py').write_bytes(new);digest=hashlib.sha256(old).hexdigest();lock={'preparer_sha256':{'ssh_auth.py':digest}}
            gates={'producer':{'repository':'goodrain/rainbond','run_id':1,'attempt':1,'source_sha':'a'*40,'workflow_path':'.github/workflows/original.yml'}}
            seen=[]
            def opener(request,timeout):seen.append(request.full_url);return io.BytesIO(old)
            result=source.restore(lock,gates,current,root/'locked',opener=opener)
            self.assertEqual((root/'locked/ssh_auth.py').read_bytes(),old);self.assertEqual((current/'ssh_auth.py').read_bytes(),new)
            self.assertEqual(lock['preparer_sha256']['ssh_auth.py'],digest);self.assertFalse(result['original_lock_rewritten'])
            self.assertIn('/'+'a'*40+'/',seen[0])


if __name__=='__main__':unittest.main()
