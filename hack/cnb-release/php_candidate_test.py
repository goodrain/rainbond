"""Bind the pre-authentication PHP scan to the post-authentication OCI push."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import tarfile
import unittest
from unittest import mock

import php_candidate as candidate
import php_repair


def lock_fixture():
    lock={'release':'v6.13.0-release','policy':{'defaults':{'php':'8.3'},'default_eligibility':{'php':['8.3']}},'scanner':'docker.io/aquasec/trivy:0.77.0@sha256:'+'f'*64,'php':{'builder':php_repair.BASE_IMAGE,'run':'docker.io/paketobuildpacks/run@sha256:'+'b'*64,'architectures':['amd64'],
                 'repair':{'recipe_version':php_repair.RECIPE_VERSION,'recipe_sha256':php_repair.file_sha(php_repair.HERE/'php-remediation.json'),
                           'go_image':'docker.io/library/golang:1.27.4@sha256:'+'c'*64}}}
    lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
    return lock


def php_metadata(root):
    root=Path(root)
    (root/'cnb').mkdir(parents=True,exist_ok=True)
    (root/'cnb/order.toml').write_text('[[order]]\n[[order.group]]\nid="paketo-buildpacks/php"\nversion="1.0.0"\n')
    for name,body in {
        'php':'[buildpack]\nid="paketo-buildpacks/php"\nversion="1.0.0"\n[[order]]\n[[order.group]]\nid="paketo-buildpacks/php-dist"\nversion="2.0.0"\n',
        'php-dist':'[buildpack]\nid="paketo-buildpacks/php-dist"\nversion="2.0.0"\n[metadata.default-versions]\nphp="8.3.*"\n[[metadata.dependencies]]\nid="php"\nversion="8.3.99"\nuri="https://example.org/php-8.3.99.tgz"\nsha256="'+'a'*64+'"\n'
    }.items():
        path=root/'cnb/buildpacks'/name/'buildpack.toml';path.parent.mkdir(parents=True);path.write_text(body)
    return root


class CandidateTests(unittest.TestCase):
    # capability_id: rainbond.release.cnb-capability-labels
    def test_labeling_rebinds_real_oci_before_scan_and_keeps_existing_provenance(self):
        with tempfile.TemporaryDirectory() as folder:
            lock,work,oldrecord=self._prepared(folder,labeled=False)
            evidence=json.loads((work/'repair/provenance.json').read_text());original=copy.deepcopy(evidence);commands=[]
            metadata=php_metadata(Path(folder).resolve()/'export')
            def command(args,**kwargs):
                commands.append([str(x) for x in args])
                if args[:2]==['crane','export']:
                    with tarfile.open(args[-1],'w') as archive:
                        archive.add(metadata/'cnb',arcname='cnb')
                if args[:2]==['crane','digest']:
                    return json.loads((work/'repair/oci/index.json').read_text())['manifests'][0]['digest']
                return ''
            with mock.patch.object(candidate,'checked',side_effect=command):
                candidate.label_candidate(lock,work,evidence,{'DOCKER_CONFIG':'/private/auth'})
            self.assertNotEqual(evidence['image'],original['image'])
            self.assertEqual({k:v for k,v in evidence.items() if k!='image'},{k:v for k,v in original.items() if k!='image'})
            self.assertEqual(json.loads((work/'repair/provenance.json').read_text()),evidence)
            self.assertEqual(candidate.verify_layout(work,evidence,candidate._contract(lock)),evidence['image'].split('@')[1])
            manifest=json.loads(candidate._blob(work/'repair/oci',json.loads((work/'repair/oci/index.json').read_text())['manifests'][0]).read_text())
            config=json.loads(candidate._blob(work/'repair/oci',manifest['config']).read_text())
            value=json.loads(config['config']['Labels']['io.rainbond.cnb.capabilities'])
            self.assertEqual(value['languages']['php'],[{'version':'8.3','default':True}])
            self.assertEqual(value['snapshot'],lock['snapshot'])
            self.assertTrue(any(row[:2]==['crane','push'] for row in commands))
            self.assertFalse(any(row[0]=='docker' for row in commands))
            self.assertFalse((work/'capability-rootfs.tar').exists())

    # capability_id: rainbond.release.cnb-capability-labels
    def test_missing_finished_metadata_or_wrong_final_digest_cannot_finish_labeling(self):
        for mode in ('missing','digest'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as folder:
                lock,work,_=self._prepared(folder,labeled=False);evidence=json.loads((work/'repair/provenance.json').read_text())
                metadata=php_metadata(Path(folder).resolve()/'export')
                def command(args,**kwargs):
                    if args[:2]==['crane','export']:
                        with tarfile.open(args[-1],'w') as archive:
                            if mode!='missing':archive.add(metadata/'cnb',arcname='cnb')
                    if args[:2]==['crane','digest']:return 'sha256:'+'0'*64
                    return ''
                with mock.patch.object(candidate,'checked',side_effect=command),self.assertRaises(ValueError):
                    candidate.label_candidate(lock,work,evidence,{})
                self.assertFalse((work/'prepared.json').exists())

    # capability_id: rainbond.release.cnb-capability-labels
    def test_prepared_record_rejects_missing_malformed_or_wrong_default_label(self):
        for mode in ('missing','malformed','default'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as folder:
                lock,work,_=self._prepared(folder,labeled=False)
                layout=work/'repair/oci';index=json.loads((layout/'index.json').read_text())
                image=json.loads(candidate._blob(layout,index['manifests'][0]).read_text())
                config=json.loads(candidate._blob(layout,image['config']).read_text())
                if mode=='malformed':config['config']['Labels']['io.rainbond.cnb.capabilities']='{'
                if mode=='default':
                    import capabilities
                    value=capabilities.generate('amd64-php',php_metadata(Path(folder).resolve()/'metadata'),lock,{'php':'8.3'})
                    value['languages']['php']=[{'version':'8.2','default':True},{'version':'8.3','default':False}]
                    config['config']['Labels']['io.rainbond.cnb.capabilities']=candidate.canonical(value).decode()
                def blob(value):
                    raw=candidate.canonical(value);digest='sha256:'+hashlib.sha256(raw).hexdigest()
                    (layout/'blobs/sha256'/digest[7:]).write_bytes(raw);return {'digest':digest,'size':len(raw)}
                image['config']={**image['config'],**blob(config)}
                index['manifests'][0]={**index['manifests'][0],**blob(image)}
                (layout/'index.json').write_bytes(candidate.canonical(index))
                evidence=json.loads((work/'repair/provenance.json').read_text())
                evidence['image']=evidence['image'].split('@')[0]+'@'+index['manifests'][0]['digest']
                scan={'blocking':[],'image':evidence['image'],'child_digest':index['manifests'][0]['digest'],'architecture':'amd64'}
                with self.assertRaises(ValueError):candidate.prepared_record(lock,evidence,work,scan)

    # capability_id: rainbond.release.cnb-capability-labels
    def test_php_default_can_follow_actual_builder_declaration_when_previous_is_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            lock,work,_=self._prepared(folder,labeled=False)
            lock['policy']['defaults']['php']='8.2';lock.pop('snapshot');lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
            evidence=json.loads((work/'repair/provenance.json').read_text());metadata=php_metadata(Path(folder).resolve()/'export')
            def command(args,**kwargs):
                if args[:2]==['crane','export']:
                    with tarfile.open(args[-1],'w') as archive:archive.add(metadata/'cnb',arcname='cnb')
                if args[:2]==['crane','digest']:
                    return json.loads((work/'repair/oci/index.json').read_text())['manifests'][0]['digest']
                return ''
            with mock.patch.object(candidate,'checked',side_effect=command):candidate.label_candidate(lock,work,evidence,{})
            layout=work/'repair/oci';image=json.loads(candidate._blob(layout,json.loads((layout/'index.json').read_text())['manifests'][0]).read_text())
            value=candidate._verify_capabilities(json.loads(candidate._blob(layout,image['config']).read_text()),lock)
            self.assertEqual(value['languages']['php'],[{'version':'8.3','default':True}])

    def test_missing_or_wrong_audited_repair_fails_before_mutation_and_future_image_is_noop(self):
        with tempfile.TemporaryDirectory() as folder,mock.patch.object(candidate,'checked') as external:
            for key,value in [('recipe_version','unknown'),('recipe_sha256','0'*64),('go_image','golang:latest')]:
                lock=lock_fixture();lock['php']['repair'][key]=value;lock.pop('snapshot');lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
                with self.assertRaises(ValueError):candidate.prepare(lock,Path(folder).resolve()/'work')
            lock=lock_fixture();lock['php'].pop('repair');lock.pop('snapshot');lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
            with self.assertRaises(ValueError):candidate.prepare(lock,Path(folder).resolve()/'work')
            lock['php']['builder']='docker.io/paketobuildpacks/builder-jammy-full@sha256:'+'d'*64
            lock.pop('snapshot');lock['snapshot']=hashlib.sha256(candidate.canonical(lock)).hexdigest()[:16]
            expected={'schema_version':1,'snapshot':lock['snapshot'],'upstream_builder':lock['php']['builder'],'repair_required':False}
            self.assertEqual(candidate.prepare(lock,Path(folder).resolve()/'work'),expected)
            self.assertEqual(candidate.publish(lock,Path(folder).resolve()/'work','unused'),expected)
            external.assert_not_called();self.assertFalse((Path(folder).resolve()/'work').exists())

    def _prepared(self, folder, *, labeled=True):
        lock=lock_fixture();work=Path(folder).resolve()/'work';work.mkdir();repair=work/'repair';repair.mkdir();layout=repair/'oci';(layout/'blobs/sha256').mkdir(parents=True);(layout/'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
        recipe=php_repair.load_recipe();targets=[r['image_path'] for r in recipe['targets']]
        evidence={'recipe_version':php_repair.RECIPE_VERSION,'recipe_sha256':lock['php']['repair']['recipe_sha256'],
                  'recipe_canonical_sha256':php_repair.RECIPE_CANONICAL_SHA256,'base_image':php_repair.BASE_IMAGE,
                  'compiler_image':lock['php']['repair']['go_image'],'architecture':'amd64','complete':True,'selected_targets':targets,'sources':[{'source_url':u,'source_commit':c} for u,c in sorted({(r['source_url'],r['source_commit']) for r in recipe['targets']})]}
        def blob(value):
            data=candidate.canonical(value);sha='sha256:'+hashlib.sha256(data).hexdigest();(layout/'blobs/sha256'/sha.split(':')[1]).write_bytes(data)
            return {'digest':sha,'size':len(data)}
        layer={**blob({'public':'fixture'}),'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip'};config=blob({'os':'linux','architecture':'amd64','rootfs':{'diff_ids':['sha256:'+'a'*64]},
                          'config':{'Labels':{'io.rainbond.php-remediation':candidate.canonical(evidence).decode()}}})
        config['mediaType']='application/vnd.oci.image.config.v1+json'
        descriptor={**blob({'schemaVersion':2,'config':config,'layers':[layer]}),'mediaType':'application/vnd.oci.image.manifest.v1+json'};(layout/'index.json').write_text(json.dumps({'schemaVersion':2,'manifests':[descriptor]}))
        if labeled:
            import capabilities
            root=php_metadata(Path(folder).resolve()/'fixture-metadata')
            digest=capabilities.label_layout(layout,capabilities.generate('amd64-php',root,lock,{'php':'8.3'}))
            descriptor=json.loads((layout/'index.json').read_text())['manifests'][0]
        evidence.update(image='127.0.0.1:12345/cnb/php:candidate@'+descriptor['digest'],layers={})
        (repair/'provenance.json').write_bytes(candidate.canonical(evidence))
        scan={'blocking':[],'image':evidence['image'],'child_digest':descriptor['digest'],'architecture':'amd64'}
        (work/'scan').mkdir();(work/'scan/classification.json').write_text(json.dumps(scan))
        record=candidate.prepared_record(lock,evidence,work,scan) if labeled else {'scanned_manifest_digest':descriptor['digest']}
        if labeled:(work/'prepared.json').write_bytes(candidate.canonical(record))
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


    # capability_id: rainbond.release.cnb-capability-labels
    def test_prepare_builds_all_targets_before_auth_scans_and_cleans_on_blockers(self):
        import shutil
        for mode in ('pass','blocked','stale'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as folder:
                fixture=Path(folder).resolve()/'fixture';fixture.mkdir();lock,oldwork,oldrecord=self._prepared(fixture,labeled=False)
                metadata=php_metadata(Path(folder).resolve()/'export')
                work=Path(folder).resolve()/'candidate';process=mock.Mock();process.poll.return_value=None
                def start(command,**kwargs):
                    self.assertEqual(command,['registry','-port=0']);kwargs['stdout'].write('serving on port 12345\n');kwargs['stdout'].flush();return process
                def build(compiler,destination,target):
                    self.assertEqual(compiler,lock['php']['repair']['go_image'])
                    self.assertEqual(destination,work/'repair');self.assertEqual(target,'127.0.0.1:12345/cnb/php:candidate')
                    shutil.copytree(oldwork/'repair',destination)
                    return json.loads((destination/'provenance.json').read_text())
                def scan(scanner,image,architecture,destination,**kwargs):
                    self.assertEqual(scanner,lock['scanner']);self.assertTrue(kwargs['allow_derived']);self.assertEqual(architecture,'amd64')
                    self.assertNotEqual(image.split('@')[1],oldrecord['scanned_manifest_digest'])
                    result={'blocking':[{'finding':{'Severity':'HIGH'}}] if mode=='blocked' else [],'image':image,
                            'child_digest':oldrecord['scanned_manifest_digest'] if mode=='stale' else image.split('@')[1],'architecture':'amd64'}
                    destination.mkdir();(destination/'classification.json').write_bytes(candidate.canonical(result));return result
                def command(args,**kwargs):
                    if args[:2]==['crane','export']:
                        with tarfile.open(args[-1],'w') as archive:archive.add(metadata/'cnb',arcname='cnb')
                    if args[:2]==['crane','digest']:
                        return json.loads((work/'repair/oci/index.json').read_text())['manifests'][0]['digest']
                    return ''
                with mock.patch.object(candidate,'checked',side_effect=command),mock.patch.object(candidate.php_smoke_scan,'native_architecture',return_value='amd64'),mock.patch.object(candidate.php_smoke_scan,'_ready'),mock.patch.object(candidate.subprocess,'Popen',side_effect=start),mock.patch.object(candidate.php_repair,'build',side_effect=build) as compile,mock.patch.object(candidate.php_header_vex,'scan_image',side_effect=scan):
                    if mode!='pass':
                        with self.assertRaises(ValueError):candidate.prepare(lock,work)
                        self.assertFalse((work/'prepared.json').exists())
                    else:
                        result=candidate.prepare(lock,work);self.assertTrue(result['complete']);self.assertEqual(len(result['selected_targets']),37)
                        self.assertEqual(json.loads((work/'prepared.json').read_text()),result)
                    compile.assert_called_once();self.assertEqual(len(compile.call_args.args),3)
                process.terminate.assert_called_once();self.assertFalse((work/'.runtime').exists())


if __name__=='__main__':unittest.main()
