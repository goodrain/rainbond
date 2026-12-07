"""Small SDK archives establish active raw coverage without rewriting old bytes."""
import copy,hashlib,io,json,tarfile,tempfile,unittest
from pathlib import Path
import offline_continuation as core
import offline_continuation_test as fixtures


class CoverageTests(unittest.TestCase):
    def fixture(self,root):
        request,online,pub,put=fixtures.ContinuationTests().fixture(root)
        old=copy.deepcopy(online);rows=[];payloads={}
        for version in('18.20.8','20.20.2','24.23.0'):
            body=('unchanged raw Node SDK '+version).encode();path='node/v'+version+'/node.tgz';payloads[path]=body
            rows.append({'id':'node','version':version,'path':path,'uri':'https://source.example/'+path,'buildpack':'paketo-buildpacks/node-engine@old',
                         'architectures':['amd64','arm64'],'sha256':hashlib.sha256(body).hexdigest()})
        old['artifacts']=rows;old['languages']={'nodejs':[{'version':r['version'],'default':r['version']=='24.23.0'}for r in rows]}
        source=put('old-sdk-source.json',old);source_records=json.loads((root/'platform-records.json').read_bytes())
        archive=root/'original-small-sdk.tar.gz'
        with tarfile.open(archive,'w:gz')as tar:
            for name,body in [('manifest.json',core.canonical(old)),*payloads.items()]:
                item=tarfile.TarInfo(name);item.size=len(body);tar.addfile(item,io.BytesIO(body))
        archive_bytes=archive.read_bytes();sha=hashlib.sha256(archive_bytes).hexdigest()
        package={'kind':'dependencies','architecture':'amd64','name':'cnb-packages-amd64.tar.gz','sha256':sha,'size':len(archive_bytes),
                 'url':old['dependency_mirror'][:-len('/dependencies')]+'/packages/'+sha+'/cnb-packages-amd64.tar.gz'}
        part={'base_manifest_sha256':source['sha256'],'artifacts':copy.deepcopy(rows),'package':package}
        entry={'source_manifest':source,'part':put('old-sdk-part.json',part),'producer_records':request['platform_producer_records'],'producer':request['platform_producer']}
        receipt={'complete':True,'architecture':'amd64','snapshot':old['snapshot'],'base_manifest_sha256':source['sha256'],
                 'resources':[{'path':path,'bytes':len(body),'sha256':hashlib.sha256(body).hexdigest(),'verified':True}for path,body in payloads.items()]}
        entry['resource_proof']=put('original-resource-receipt.json',receipt)
        online=copy.deepcopy(old);online['snapshot']='2'*16;online['dependency_mirror']='https://public.example/cnb/releases/'+'2'*16+'/dependencies'
        online['artifacts']=[copy.deepcopy(rows[-1])];online['artifacts'][0]['buildpack']='paketo-buildpacks/node-engine@new'
        online['languages']={'nodejs':[{'version':'24.23.0','default':True}]};online['images']={'changed-builder':'separate image proof'}
        return {'cnb_parts':{'dependencies-amd64':entry}},old,part,online,archive,archive_bytes
    def test_catalog_subset_and_new_builder_keep_original_package_url_sha_and_inner_manifest(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();req,old,part,current,archive,before=self.fixture(root)
            packages,evidence,missing=core.select_cnb_parts(req,root,current,core.sha(core.canonical(current)))
            self.assertEqual(packages,[part['package']]);self.assertEqual(archive.read_bytes(),before)
            self.assertEqual(evidence[0]['coverage']['covered_artifact_count'],1);self.assertEqual(evidence[0]['coverage']['archive_extra_artifact_count'],2)
            self.assertFalse(evidence[0]['original_archive_rewritten']);self.assertEqual(evidence[0]['source_snapshot'],old['snapshot'])
            with tarfile.open(archive)as tar:
                self.assertEqual(json.load(tar.extractfile('manifest.json'))['languages'],old['languages'])
                for row in evidence[0]['coverage']['covered_artifacts']:
                    member=tar.getmember(row['path']);body=tar.extractfile(member).read()
                    self.assertEqual(member.size,row['bytes']);self.assertEqual(hashlib.sha256(body).hexdigest(),row['sha256'])
            self.assertEqual(current['languages']['nodejs'],[{'version':'24.23.0','default':True}])
    def test_new_payload_or_changed_raw_sha_requests_new_sdk_part_without_rebinding_old_sha(self):
        for case in('new','changed'):
            with self.subTest(case=case),tempfile.TemporaryDirectory()as d:
                root=Path(d).resolve();req,old,part,current,archive,before=self.fixture(root)
                if case=='new':
                    row=copy.deepcopy(current['artifacts'][0]);row.update(id='npm-payload',version='reviewed',path='vendor/npm/payload.tgz',uri='https://source.example/vendor/npm/payload.tgz',sha256='f'*64);current['artifacts'].append(row)
                else:current['artifacts'][0]['sha256']='f'*64
                packages,evidence,missing=core.select_cnb_parts(req,root,current,core.sha(core.canonical(current)))
                self.assertEqual(packages,[]);self.assertEqual(evidence,[]);self.assertIn({'kind':'dependencies','architecture':'amd64'},missing)
                self.assertEqual(archive.read_bytes(),before)
    def test_corrupt_original_part_claims_cannot_be_treated_as_a_benign_missing_sdk(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();req,old,part,current,archive,before=self.fixture(root)
            part['artifacts'][0]['sha256']='0'*64;raw=core.canonical(part);(root/'tampered.json').write_bytes(raw)
            req['cnb_parts']['dependencies-amd64']['part']={'path':'tampered.json','sha256':core.sha(raw)}
            with self.assertRaises(ValueError):core.select_cnb_parts(req,root,current,core.sha(core.canonical(current)))
    def test_same_digest_at_another_relative_path_and_missing_byte_receipt_are_not_coverage(self):
        for case in('path','bytes','receipt'):
            with self.subTest(case=case),tempfile.TemporaryDirectory()as d:
                root=Path(d).resolve();req,old,part,current,archive,before=self.fixture(root)
                if case=='path':current['artifacts'][0]['path']='other-location/node.tgz'
                elif case=='bytes':current['artifacts'][0]['size']=999999
                else:req['cnb_parts']['dependencies-amd64'].pop('resource_proof')
                packages,evidence,missing=core.select_cnb_parts(req,root,current,core.sha(core.canonical(current)))
                self.assertEqual(packages,[]);self.assertIn({'kind':'dependencies','architecture':'amd64'},missing)


if __name__=='__main__':unittest.main()
