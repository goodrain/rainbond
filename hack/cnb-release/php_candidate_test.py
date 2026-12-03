"""Bind the pre-authentication PHP scan to the post-authentication OCI push."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import php_candidate as candidate
import php_repair


def lock_fixture():
    lock={'scanner':'docker.io/aquasec/trivy:0.77.0@sha256:'+'f'*64,'php':{'builder':php_repair.BASE_IMAGE,'run':'docker.io/paketobuildpacks/run@sha256:'+'b'*64,'architectures':['amd64'],
                 'repair':{'recipe_version':php_repair.RECIPE_VERSION,'recipe_sha256':php_repair.file_sha(php_repair.HERE/'php-remediation.json'),
                           'go_image':'docker.io/library/golang:1.27.4@sha256:'+'c'*64}}}
    lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
    return lock


class CandidateTests(unittest.TestCase):
    def test_missing_or_wrong_audited_repair_fails_before_mutation_and_future_image_is_noop(self):
        with tempfile.TemporaryDirectory() as folder,mock.patch.object(candidate,'checked') as external:
            for key,value in [('recipe_version','unknown'),('recipe_sha256','0'*64),('go_image','golang:latest')]:
                lock=lock_fixture();lock['php']['repair'][key]=value;lock.pop('snapshot');lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
                with self.assertRaises(ValueError):candidate.prepare(lock,Path(folder)/'work')
            lock=lock_fixture();lock['php'].pop('repair');lock.pop('snapshot');lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
            with self.assertRaises(ValueError):candidate.prepare(lock,Path(folder)/'work')
            lock['php']['builder']='docker.io/paketobuildpacks/builder-jammy-full@sha256:'+'d'*64
            lock.pop('snapshot');lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
            expected={'schema_version':1,'snapshot':lock['snapshot'],'upstream_builder':lock['php']['builder'],'repair_required':False}
            self.assertEqual(candidate.prepare(lock,Path(folder)/'work'),expected)
            self.assertEqual(candidate.publish(lock,Path(folder)/'work','unused'),expected)
            external.assert_not_called();self.assertFalse((Path(folder)/'work').exists())

    def _prepared(self, folder):
        lock=lock_fixture();work=Path(folder)/'work';work.mkdir();repair=work/'repair';repair.mkdir();layout=repair/'oci';(layout/'blobs/sha256').mkdir(parents=True)
        recipe=php_repair.load_recipe();targets=[r['image_path'] for r in recipe['targets']]
        evidence={'recipe_version':php_repair.RECIPE_VERSION,'recipe_sha256':lock['php']['repair']['recipe_sha256'],
                  'recipe_canonical_sha256':php_repair.RECIPE_CANONICAL_SHA256,'base_image':php_repair.BASE_IMAGE,
                  'compiler_image':lock['php']['repair']['go_image'],'architecture':'amd64','complete':True,'selected_targets':targets,'sources':[{'source_url':u,'source_commit':c} for u,c in sorted({(r['source_url'],r['source_commit']) for r in recipe['targets']})]}
        def blob(value):
            data=candidate.canonical(value);sha='sha256:'+hashlib.sha256(data).hexdigest();(layout/'blobs/sha256'/sha.split(':')[1]).write_bytes(data)
            return {'digest':sha,'size':len(data)}
        layer=blob({'public':'fixture'});config=blob({'os':'linux','architecture':'amd64','rootfs':{'diff_ids':['sha256:'+'a'*64]},
                          'config':{'Labels':{'io.rainbond.php-remediation':candidate.canonical(evidence).decode()}}})
        descriptor=blob({'schemaVersion':2,'config':config,'layers':[layer]});(layout/'index.json').write_text(json.dumps({'schemaVersion':2,'manifests':[descriptor]}))
        evidence.update(image='127.0.0.1:12345/cnb/php:candidate@'+descriptor['digest'],layers={})
        (repair/'provenance.json').write_bytes(candidate.canonical(evidence))
        scan={'blocking':[],'image':evidence['image'],'child_digest':descriptor['digest'],'architecture':'amd64'}
        (work/'scan').mkdir();(work/'scan/classification.json').write_text(json.dumps(scan))
        record=candidate.prepared_record(lock,evidence,work,scan)
        (work/'prepared.json').write_bytes(candidate.canonical(record))
        return lock,work,record

    def test_publish_pushes_only_fixed_verified_oci_without_running_source(self):
        with tempfile.TemporaryDirectory() as folder:
            lock,work,record=self._prepared(folder);commands=[]
            def command(args,**kwargs):
                commands.append([str(x) for x in args])
                if args[:2]==['crane','digest']:
                    if len(commands)==1:raise RuntimeError('MANIFEST_UNKNOWN')
                    return record['scanned_manifest_digest']
                return ''
            with mock.patch.object(candidate,'checked',side_effect=command),mock.patch.object(php_repair,'build') as build:
                result=candidate.publish(lock,work,'docker.io/rainbond/php:candidate')
                build.assert_not_called()
            self.assertEqual(result['image'],'docker.io/rainbond/php:candidate@'+record['scanned_manifest_digest'])
            self.assertTrue(result['complete']);self.assertEqual(len(result['selected_targets']),37)
            self.assertIn(['crane','push',str(work/'repair/oci'),'docker.io/rainbond/php:candidate'],commands)

    def test_tampered_layout_partial_provenance_or_different_lock_cannot_push(self):
        for mode in ('layout','partial','lock','scan','path'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as folder:
                lock,work,record=self._prepared(folder)
                if mode=='layout':(work/'repair/oci/index.json').write_text('{}')
                if mode=='partial':record['complete']=False;(work/'prepared.json').write_bytes(candidate.canonical(record))
                if mode=='lock':lock['php']['run']='changed'
                if mode=='scan':(work/'scan/classification.json').write_text('{"blocking":[]}')
                if mode=='path':(work/'repair/oci').rename(work/'other');(work/'repair/oci').symlink_to(work/'other',target_is_directory=True)
                with mock.patch.object(candidate,'checked') as external,self.assertRaises(ValueError):candidate.publish(lock,work,'docker.io/rainbond/php:candidate')
                external.assert_not_called()

    def test_wrong_destination_digest_fails_after_push(self):
        with tempfile.TemporaryDirectory() as folder:
            lock,work,record=self._prepared(folder)
            with mock.patch.object(candidate,'checked',side_effect=[RuntimeError('MANIFEST_UNKNOWN'),'', 'sha256:'+'e'*64]),self.assertRaises(ValueError):
                candidate.publish(lock,work,'docker.io/rainbond/php:candidate')


    def test_prepare_builds_all_targets_before_auth_scans_and_cleans_on_blockers(self):
        import shutil
        for blocked in (False,True):
            with self.subTest(blocked=blocked),tempfile.TemporaryDirectory() as folder:
                fixture=Path(folder)/'fixture';fixture.mkdir();lock,oldwork,oldrecord=self._prepared(fixture)
                work=Path(folder)/'candidate';process=mock.Mock();process.poll.return_value=None
                def start(command,**kwargs):
                    self.assertEqual(command,['registry','-port=0']);kwargs['stdout'].write('serving on port 12345\n');kwargs['stdout'].flush();return process
                def build(compiler,destination,target):
                    self.assertEqual(compiler,lock['php']['repair']['go_image'])
                    self.assertEqual(destination,work/'repair');self.assertEqual(target,'127.0.0.1:12345/cnb/php:candidate')
                    shutil.copytree(oldwork/'repair',destination)
                    return json.loads((destination/'provenance.json').read_text())
                def scan(scanner,image,architecture,destination,**kwargs):
                    self.assertEqual(scanner,lock['scanner']);self.assertTrue(kwargs['allow_derived']);self.assertEqual(architecture,'amd64')
                    result={'blocking':[{'finding':{'Severity':'HIGH'}}] if blocked else [],'image':image,
                            'child_digest':oldrecord['scanned_manifest_digest'],'architecture':'amd64'}
                    destination.mkdir();(destination/'classification.json').write_bytes(candidate.canonical(result));return result
                with mock.patch.object(candidate.php_smoke_scan,'native_architecture',return_value='amd64'),mock.patch.object(candidate.php_smoke_scan,'_ready'),mock.patch.object(candidate.subprocess,'Popen',side_effect=start),mock.patch.object(candidate.php_repair,'build',side_effect=build) as compile,mock.patch.object(candidate.php_header_vex,'scan_image',side_effect=scan):
                    if blocked:
                        with self.assertRaises(ValueError):candidate.prepare(lock,work)
                        self.assertFalse((work/'prepared.json').exists())
                    else:
                        result=candidate.prepare(lock,work);self.assertTrue(result['complete']);self.assertEqual(len(result['selected_targets']),37)
                        self.assertEqual(json.loads((work/'prepared.json').read_text()),result)
                    compile.assert_called_once();self.assertEqual(len(compile.call_args.args),3)
                process.terminate.assert_called_once();self.assertFalse((work/'.runtime').exists())


if __name__=='__main__':unittest.main()
