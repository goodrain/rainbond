import copy,hashlib,json,unittest
from unittest.mock import patch

import previous_ready
from inventory_test import artifact,manifest


def encode(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()


class PreviousSourceTests(unittest.TestCase):
    def fixture(self):
        lock={'release':'v0.0.1-release','sources':{},'worker_sha256':{'worker':'1'*64},'preparer_sha256':{'old.py':'2'*64},'buildkit':{}}
        lock['snapshot']=hashlib.sha256(encode(lock)).hexdigest()[:16];raw_lock=encode(lock)
        value=manifest(artifact('same/sdk.tgz',b'public SDK'));value.update(release=lock['release'],snapshot=lock['snapshot'],sources={},worker_sha256=lock['worker_sha256'],lock_sha256=hashlib.sha256(raw_lock).hexdigest(),smoke_architectures=['amd64','arm64'],dependency_mirror='https://public.example.com/cnb/releases/'+lock['snapshot']+'/dependencies',packages=[])
        for kind,arch in(('dependencies','amd64'),('dependencies','arm64'),('images','all')):value['packages'].append({'kind':kind,'architecture':arch,'sha256':'3'*64,'size':100,'url':'https://public.example.com/package'})
        return value,lock,raw_lock
    def test_previous_snapshot_mirror_and_known_artifacts_are_bound_to_real_old_lock(self):
        value,lock,raw_lock=self.fixture()
        with patch.object(previous_ready.buildkit_proof,'verify_ready'),patch.object(previous_ready.buildkit_proof,'verify_lock'):
            result=previous_ready.validate(encode(value),raw_lock)
        self.assertEqual(result['dependency_mirror'],value['dependency_mirror']);self.assertEqual(result['artifacts'],value['artifacts'])
        self.assertEqual(result['manifest_sha256'],hashlib.sha256(encode(value)).hexdigest())
    def test_wrong_lock_snapshot_smokes_or_pending_sha_never_authorizes_history(self):
        value,lock,raw_lock=self.fixture()
        cases=[]
        bad=copy.deepcopy(value);bad['lock_sha256']='0'*64;cases.append(bad)
        bad=copy.deepcopy(value);bad['smoke_architectures']=['amd64'];cases.append(bad)
        bad=copy.deepcopy(value);bad['artifacts'][0]['sha256']='';cases.append(bad)
        for bad in cases:
            with self.subTest(bad=bad['lock_sha256']),patch.object(previous_ready.buildkit_proof,'verify_ready'),patch.object(previous_ready.buildkit_proof,'verify_lock'),self.assertRaises(ValueError):previous_ready.validate(encode(bad),raw_lock)
