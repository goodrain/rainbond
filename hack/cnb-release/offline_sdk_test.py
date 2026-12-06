import hashlib,io,tempfile,unittest
from pathlib import Path
import offline_sdk as sdk


class SDKTests(unittest.TestCase):
    def test_missing_original_sdk_checksum_text_is_read_first_and_whole_hash_checked(self):
        payload=b'actual SDK raw fixture';digest=hashlib.sha256(payload).hexdigest();bodies={};plans={};resolution={'architectures':{}}
        for arch in('amd64','arm64'):
            binary='rke2.linux-'+arch+'.tar.gz';names=['sha256sum-'+arch+'.txt',binary]
            plans[arch]=[{'Name':name,'URLs':['https://github.com/example/sdk/releases/download/fixed/'+name],'SHA256':'','Required':True}for name in names]
            resolution['architectures'][arch]={'missing':plans[arch]}
            bodies[plans[arch][0]['URLs'][0]]=(digest+'  '+binary+'\n').encode();bodies[plans[arch][1]['URLs'][0]]=payload
        calls=[]
        def opener(request,timeout):calls.append(request.full_url);return io.BytesIO(bodies[request.full_url])
        with tempfile.TemporaryDirectory()as d:
            receipt,root=sdk.fetch_missing(resolution,plans,Path(d)/'missing',opener=opener)
            self.assertEqual(len(receipt['files']),4);self.assertTrue('sha256sum-'in calls[0])
            self.assertEqual((root/'blobs/sha256'/digest).read_bytes(),payload)
            self.assertEqual(sum(r['sha256']==digest for r in receipt['files']),2)
        bad=dict(resolution);bodies[plans['arm64'][1]['URLs'][0]]=b'corrupt whole SDK fixture'
        with tempfile.TemporaryDirectory()as d,self.assertRaises(ValueError):sdk.fetch_missing(bad,plans,Path(d)/'missing',opener=opener)


if __name__=='__main__':unittest.main()
