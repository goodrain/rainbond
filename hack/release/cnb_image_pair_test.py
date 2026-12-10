"""Local authored OCI metadata fixtures; never actual daily/latest evidence."""
import copy
import json
import unittest

import cnb_image_pair as pair


def encode(value):
    return json.dumps(value,sort_keys=True,separators=(',',':')).encode()


class Registry:
    def __init__(self):
        self.manifests={};self.blobs={};self.tags={};self.calls=[];self.copies=[];self.auths=0
    def manifest(self,repo,value):
        raw=encode(value);digest='sha256:'+pair.sha(raw);self.manifests[repo+'@'+digest]=raw
        return digest,raw
    def config(self,repo,value):
        raw=encode(value);digest='sha256:'+pair.sha(raw);self.blobs[repo+'@'+digest]=raw
        return {'digest':digest,'size':len(raw),'mediaType':'application/vnd.oci.image.config.v1+json'}
    def get_manifest(self,reference,missing=False):
        self.calls.append(('manifest',reference,missing))
        key=self.tags.get(reference,reference)
        if key not in self.manifests:
            if missing:return None
            raise ValueError('fixture original manifest missing')
        return self.manifests[key]
    def get_blob(self,reference):
        self.calls.append(('blob',reference));return self.blobs[reference]
    def authenticate(self):self.auths+=1
    def copy(self,source,target):
        self.copies.append((source,target));source_repo,_,digest=pair.image_reference(source)
        target_repo,_,_=pair.tag_reference(target)
        self.tags[target]=target_repo+'@'+digest
        for key,raw in list(self.manifests.items()):
            if key.startswith(source_repo+'@'):self.manifests[target_repo+'@'+key.split('@')[1]]=raw
        for key,raw in list(self.blobs.items()):
            if key.startswith(source_repo+'@'):self.blobs[target_repo+'@'+key.split('@')[1]]=raw


def synthetic_capabilities(config,architecture=None):
    """Explicit unit seam until the daily producer's schema2 is fixed/merged."""
    try:value=json.loads(config['config']['Labels'][pair.LABEL])
    except (KeyError,ValueError):raise ValueError('fixture capability document rejected')from None
    if value['architecture']!=architecture:raise ValueError('fixture architecture differs')
    return value


# capability_id: rainbond.release.cnb-paired-image-publication
class CnbImagePairTests(unittest.TestCase):
    def fixture(self):
        registry=Registry();images={};architectures={};identity={'release':'v9.99.0-release','snapshot':'1'*16}
        originals={}
        def image(role,arches,caps=None):
            repo='docker.io/rainbond/'+pair.REPOSITORIES[role];children=[]
            for arch in arches:
                labels={'existing.label':'preserve-'+role,'io.buildpacks.builder.metadata':'original-standard'}
                if caps:
                    value={**identity,'schema_version':2,'architecture':arch,'image_role':role,
                        'languages':{'php'if role=='php_builder'else'java':[{'version':'8.4.1'if role=='php_builder'else'21.0.1','default':True}]},
                        'upstream':{'run':{'digest':caps['digest']}},'paired_run':copy.deepcopy(caps)}
                    labels[pair.LABEL]=encode(value).decode()
                config={'os':'linux','architecture':arch,'config':{'Labels':labels,'Env':['PRESERVE=runtime-config']}}
                desc=registry.config(repo,config)
                body={'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json','config':desc,
                      'layers':[{'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip','digest':'sha256:'+'8'*64,'size':17}]}
                digest,raw=registry.manifest(repo,body)
                children.append({'mediaType':body['mediaType'],'digest':digest,'size':len(raw),'platform':{'os':'linux','architecture':arch}})
            top={'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json','manifests':children}
            digest,raw=registry.manifest(repo,top);tag=repo+':9.99.0-cnb.'+'1'*16+'.job7'
            registry.tags[tag]=repo+'@'+digest;images[role]=tag+'@'+digest;architectures[role]=list(arches)
            originals[role]={'root':raw,'configs':{key:raw for key,raw in registry.blobs.items()if key.startswith(repo+'@')}}
            return {'kind':'image','reference':images[role],'tag':tag.rsplit(':',1)[1],'digest':digest,
                    'latest':pair.PLATFORM_NAMESPACE+'/'+pair.REPOSITORIES[role]+':latest@'+digest}
        run=image('run',('amd64','arm64'));php_run=image('php_run',('amd64','arm64'))
        image('builder',('amd64','arm64'),run);image('php_builder',('amd64',),php_run)
        for role in pair.ROLES:
            registry.copy(images[role],pair.PLATFORM_NAMESPACE+'/'+pair.REPOSITORIES[role]+':latest')
        registry.copies=[];registry.calls=[]
        manifest={'release':'v6.13.0-release','lock_sha256':'b'*64,'images':{**images,'buildkit':'docker.io/rainbond/buildkit:accepted@sha256:'+'7'*64},
            'image_architectures':{**architectures,'buildkit':['amd64','arm64']}}
        return registry,manifest,originals
    def capture(self,registry,manifest):
        return pair.capture('v6.13.0-release',manifest,'a'*64,'b'*64,registry,read_capabilities=synthetic_capabilities)
    def publish(self,selection,registry,manifest):
        return pair.publish(selection,manifest,'a'*64,'b'*64,registry,registry.copy,registry.authenticate,
                            read_capabilities=synthetic_capabilities)
    def relabel(self,registry,manifest,role,change):
        repo=pair.PLATFORM_NAMESPACE+'/'+pair.REPOSITORIES[role];raw=registry.get_manifest(repo+':latest');root=json.loads(raw)
        child=root['manifests'][0];body=json.loads(registry.manifests[repo+'@'+child['digest']]);desc=body['config']
        config=json.loads(registry.blobs[repo+'@'+desc['digest']]);change(config)
        body['config']=registry.config(repo,config);digest,raw=registry.manifest(repo,body)
        child.update(digest=digest,size=len(raw));digest,_=registry.manifest(repo,root)
        registry.tags[repo+':latest']=repo+'@'+digest
        old=manifest['images'][role];manifest['images'][role]=old.split('@')[0]+'@'+digest
    def test_capture_latest_once_and_run_comes_only_from_builder_labels(self):
        registry,manifest,_=self.fixture();selection=self.capture(registry,manifest)
        self.assertEqual(selection['platform_version'],'v6.13.0-release')
        self.assertEqual(selection['daily_identity']['release'],'v9.99.0-release')
        latest=[call[1]for call in registry.calls if call[0]=='manifest'and call[1].endswith(':latest')]
        self.assertCountEqual(latest,[pair.PLATFORM_NAMESPACE+'/ubuntu-noble-builder:latest',pair.PLATFORM_NAMESPACE+'/builder-jammy-full:latest'])
        self.assertFalse(any(call[1].startswith('docker.io/')for call in registry.calls))
        self.assertTrue(all(row['reference'].startswith(pair.PLATFORM_NAMESPACE+'/')for row in selection['roles'].values()))
        self.assertEqual(set(selection['pairs']['builder']['paired_run']),{'kind','reference','tag','digest','latest'})
        self.assertEqual(selection['roles']['php_builder']['architectures'],['amd64'])
        self.assertEqual(selection['roles']['php_run']['architectures'],['amd64','arm64'])
        self.assertNotIn('PRESERVE=runtime-config',json.dumps(selection))
    def test_validation_and_publication_never_resolve_moved_latest(self):
        registry,manifest,_=self.fixture();selection=self.capture(registry,manifest)
        for key in registry.tags:
            if key.endswith(':latest'):registry.tags[key]='changed-after-selection'
        registry.calls=[];self.publish(selection,registry,manifest)
        self.assertFalse(any(call[0]=='manifest'and call[1].endswith(':latest')for call in registry.calls))
    def test_platform_tag_is_full_input_and_copy_preserves_root_config_and_label_bytes(self):
        registry,manifest,originals=self.fixture();selection=self.capture(registry,manifest)
        receipt=self.publish(selection,registry,manifest)
        self.assertIs(receipt['verified'],True);self.assertIs(receipt['platform_deployed'],False)
        self.assertEqual(len(registry.copies),4)
        self.assertEqual(registry.auths,1)
        for source,target in registry.copies:
            self.assertTrue(target.endswith(':v6.13.0-release'))
            self.assertTrue(target.startswith(pair.PLATFORM_NAMESPACE+'/'))
            self.assertEqual(registry.get_manifest(source),registry.get_manifest(target))
        for role,original in originals.items():
            for namespace in (pair.PLATFORM_NAMESPACE,):
                target=namespace+'/'+pair.REPOSITORIES[role]
                self.assertEqual(registry.get_manifest(target+':v6.13.0-release'),original['root'])
                for source,raw in original['configs'].items():self.assertEqual(registry.blobs[target+'@'+source.split('@')[1]],raw)
    def test_all_destinations_are_preflighted_before_any_authentication_or_copy(self):
        registry,manifest,_=self.fixture();selection=self.capture(registry,manifest)
        target='registry.cn-hangzhou.aliyuncs.com/goodrain/'+pair.REPOSITORIES['builder']+':v6.13.0-release'
        registry.tags[target]='unrelated';registry.manifests['unrelated']=b'unrelated-root'
        with self.assertRaises(ValueError):self.publish(selection,registry,manifest)
        self.assertEqual(registry.auths,0);self.assertEqual(registry.copies,[])
    def test_already_correct_destinations_are_idempotent_and_need_no_auth(self):
        registry,manifest,_=self.fixture();selection=self.capture(registry,manifest);self.publish(selection,registry,manifest)
        registry.copies=[];registry.auths=0;self.publish(selection,registry,manifest)
        self.assertEqual(registry.auths,0);self.assertEqual(registry.copies,[])
    def test_selection_or_manifest_lock_version_mutations_cannot_publish(self):
        registry,manifest,_=self.fixture();selection=self.capture(registry,manifest)
        for change in (lambda x:x.update(platform_version='v6.14.0-release'),lambda x:x.update(manifest_sha256='f'*64),
                       lambda x:x['daily_identity'].update(release='another'),lambda x:x['roles']['run'].update(digest='sha256:'+'f'*64),
                       lambda x:x.update(roles=[]),lambda x:x.update(pairs=None)):
            with self.subTest(change=change):
                altered=copy.deepcopy(selection);change(altered)
                with self.assertRaises(ValueError):self.publish(altered,registry,manifest)
        self.assertEqual(registry.auths,0);self.assertEqual(registry.copies,[])
        for key,value in [('release','v6.12.0-release'),('lock_sha256','c'*64)]:
            altered=copy.deepcopy(manifest);altered[key]=value
            with self.assertRaises(ValueError):self.capture(registry,altered)
    def test_actual_latest_must_equal_the_accepted_candidate_or_require_new_evidence(self):
        registry,manifest,_=self.fixture();manifest['images']['builder']=manifest['images']['builder'].split('@')[0]+'@sha256:'+'f'*64
        with self.assertRaisesRegex(ValueError,'prepare|accepted'):self.capture(registry,manifest)
    def test_missing_pair_or_conflicting_architecture_pair_is_rejected(self):
        for change in (lambda c:c['config']['Labels'].pop(pair.LABEL),
                       lambda c:c['config']['Labels'].__setitem__(pair.LABEL,'not-json'),
                       lambda c:c['config']['Labels'].__setitem__(pair.LABEL,encode({**json.loads(c['config']['Labels'][pair.LABEL]),'paired_run':{'kind':'image','reference':'docker.io/rainbond/ubuntu-noble-run:latest@sha256:'+'f'*64,'tag':'latest','digest':'sha256:'+'f'*64}}).decode())):
            registry,manifest,_=self.fixture();self.relabel(registry,manifest,'builder',change)
            with self.assertRaises(ValueError):self.capture(registry,manifest)
    def test_schema1_without_pair_is_rejected_even_with_the_real_canonical_reader(self):
        registry,manifest,_=self.fixture()
        def old(config):
            value=json.loads(config['config']['Labels'][pair.LABEL]);value={key:value[key]for key in('schema_version','release','snapshot','architecture','languages')};value['schema_version']=1
            config['config']['Labels'][pair.LABEL]=encode(value).decode()
        self.relabel(registry,manifest,'builder',old)
        with self.assertRaises(ValueError):pair.capture('v6.13.0-release',manifest,'a'*64,'b'*64,registry)
    def test_complete_index_attestation_graph_is_preserved_without_reading_layers(self):
        registry,manifest,_=self.fixture();repo=pair.PLATFORM_NAMESPACE+'/'+pair.REPOSITORIES['builder']
        root=json.loads(registry.get_manifest(repo+':latest'));native=copy.deepcopy(root['manifests'][0])
        payload=b'opaque attestation payload';blob_digest='sha256:'+pair.sha(payload)
        registry.blobs[repo+'@'+blob_digest]=payload
        attestation_config=registry.config(repo,{'os':'unknown','architecture':'unknown','config':{}})
        artifact={'schemaVersion':2,'mediaType':'application/vnd.oci.image.manifest.v1+json',
            'config':attestation_config,'layers':[{'mediaType':'application/vnd.in-toto+json',
            'digest':blob_digest,'size':len(payload)}],'subject':native}
        artifact_digest,raw=registry.manifest(repo,artifact)
        root['manifests'].append({'digest':artifact_digest,'size':len(raw),'mediaType':artifact['mediaType']})
        digest,raw_root=registry.manifest(repo,root);registry.tags[repo+':latest']=repo+'@'+digest
        manifest['images']['builder']=manifest['images']['builder'].split('@')[0]+'@'+digest
        selection=self.capture(registry,manifest)
        self.assertIn(artifact_digest,selection['roles']['builder']['metadata_digests'])
        self.assertFalse(any(call[0]=='blob'and call[1].endswith('@'+blob_digest)for call in registry.calls))
        self.publish(selection,registry,manifest)
        target='registry.cn-hangzhou.aliyuncs.com/goodrain/'+pair.REPOSITORIES['builder']
        self.assertEqual(registry.get_manifest(target+':v6.13.0-release'),raw_root)
        self.assertEqual(registry.manifests[target+'@'+artifact_digest],encode(artifact))
        self.assertEqual(registry.blobs[target+'@'+blob_digest],payload)

    def test_standard_artifact_manifest_is_explicitly_unsupported_not_fake_schema2_support(self):
        registry,manifest,_=self.fixture();repo=pair.PLATFORM_NAMESPACE+'/'+pair.REPOSITORIES['builder']
        root=json.loads(registry.get_manifest(repo+':latest'))
        artifact={'mediaType':'application/vnd.oci.artifact.manifest.v1+json',
            'artifactType':'application/vnd.in-toto+json','blobs':[]}
        digest,raw=registry.manifest(repo,artifact)
        root['manifests'].append({'digest':digest,'size':len(raw),'mediaType':artifact['mediaType']})
        root_digest,_=registry.manifest(repo,root);registry.tags[repo+':latest']=repo+'@'+root_digest
        manifest['images']['builder']=manifest['images']['builder'].split('@')[0]+'@'+root_digest
        with self.assertRaisesRegex(ValueError,'artifact manifest format is unsupported'):
            self.capture(registry,manifest)
        self.assertEqual(registry.auths,0);self.assertEqual(registry.copies,[])

    def test_label_cannot_redirect_run_metadata_to_a_foreign_namespace(self):
        registry,manifest,_=self.fixture()
        def foreign(config):
            value=json.loads(config['config']['Labels'][pair.LABEL])
            value['paired_run']['reference']=value['paired_run']['reference'].replace('docker.io/rainbond/','unapproved.example/rainbond/')
            config['config']['Labels'][pair.LABEL]=encode(value).decode()
        self.relabel(registry,manifest,'php_builder',foreign);registry.calls=[]
        with self.assertRaisesRegex(ValueError,'repository'):self.capture(registry,manifest)
        self.assertFalse(any('unapproved.example'in call[1]for call in registry.calls))

    def test_original_label_can_name_the_canonical_aliyun_run_alias(self):
        registry,manifest,_=self.fixture()
        def domestic(config):
            value=json.loads(config['config']['Labels'][pair.LABEL])
            value['paired_run']['reference']=value['paired_run']['reference'].replace('docker.io/rainbond/',pair.PLATFORM_NAMESPACE+'/')
            config['config']['Labels'][pair.LABEL]=encode(value).decode()
        self.relabel(registry,manifest,'php_builder',domestic);registry.calls=[]
        selection=self.capture(registry,manifest)
        self.assertTrue(selection['pairs']['php_builder']['paired_run']['reference'].startswith(pair.PLATFORM_NAMESPACE+'/'))
        self.assertFalse(any(call[1].startswith('docker.io/')for call in registry.calls))
        self.publish(selection,registry,manifest)
        self.assertEqual(len(registry.copies),4)

    def test_run_latest_label_binding_is_required_exact_and_never_independently_resolved(self):
        changes={
            'missing':lambda row:row.pop('latest'),
            'different-digest':lambda row:row.update(latest=row['latest'].split('@')[0]+'@sha256:'+'f'*64),
            'different-repository':lambda row:row.update(latest=row['latest'].replace('/run-jammy-full:', '/unrelated-run:')),
            'different-namespace':lambda row:row.update(latest=row['latest'].replace('/goodrain/', '/unapproved/')),
            'candidate-tag':lambda row:row.update(latest=row['reference']),
            'unversioned-tag':lambda row:row.update(latest=row['latest'].split('@')[0]),
            'no-tag':lambda row:row.update(latest=row['latest'].replace(':latest@','@')),
        }
        for name,change in changes.items():
            with self.subTest(mutation=name):
                registry,manifest,_=self.fixture()
                def malformed(config):
                    value=json.loads(config['config']['Labels'][pair.LABEL]);change(value['paired_run'])
                    config['config']['Labels'][pair.LABEL]=encode(value).decode()
                self.relabel(registry,manifest,'php_builder',malformed);registry.calls=[]
                with self.assertRaises(ValueError):self.capture(registry,manifest)
                self.assertFalse(any(call[0]=='manifest'and pair.REPOSITORIES['php_run']+':latest'in call[1]
                                     for call in registry.calls))
                self.assertEqual(registry.copies,[]);self.assertEqual(registry.auths,0)

    def test_normal_and_php_pair_cannot_mix_two_producer_build_ids(self):
        registry,manifest,_=self.fixture()
        def another(config):
            value=json.loads(config['config']['Labels'][pair.LABEL])
            value['paired_run']['tag']=value['paired_run']['tag'].replace('.job7','.job8')
            value['paired_run']['reference']=value['paired_run']['reference'].replace('.job7@','.job8@')
            config['config']['Labels'][pair.LABEL]=encode(value).decode()
        self.relabel(registry,manifest,'php_builder',another)
        with self.assertRaisesRegex(ValueError,'mix'):self.capture(registry,manifest)

    def test_wrong_config_hash_or_actual_architecture_is_rejected(self):
        registry,manifest,_=self.fixture();key=next(key for key in registry.blobs if key.startswith(pair.PLATFORM_NAMESPACE+'/'));registry.blobs[key]+=b'corruption'
        with self.assertRaises(ValueError):self.capture(registry,manifest)
        registry,manifest,_=self.fixture();manifest['image_architectures']['builder']=['amd64']
        with self.assertRaises(ValueError):self.capture(registry,manifest)
    def test_read_only_verification_requires_every_published_target_and_has_no_writes(self):
        registry,manifest,_=self.fixture();selection=self.capture(registry,manifest)
        self.publish(selection,registry,manifest);registry.calls=[];registry.copies=[];registry.auths=0
        self.assertIs(pair.verify_targets(selection,registry),True)
        self.assertFalse(any(call[1].endswith(':latest')for call in registry.calls))
        self.assertEqual(registry.copies,[]);self.assertEqual(registry.auths,0)
        original_tags=copy.deepcopy(registry.tags)
        for role in pair.ROLES:
            for mutation in ('missing','changed'):
                with self.subTest(role=role,mutation=mutation):
                    registry.tags=copy.deepcopy(original_tags)
                    target=pair.PLATFORM_NAMESPACE+'/'+pair.REPOSITORIES[role]+':v6.13.0-release'
                    if mutation=='missing':registry.tags.pop(target)
                    else:
                        repository,_,_=pair.tag_reference(target)
                        registry.manifests[repository+'@sha256:'+'f'*64]=b'changed published target'
                        registry.tags[target]=repository+'@sha256:'+'f'*64
                    with self.assertRaises(ValueError):pair.verify_targets(selection,registry)
                    self.assertEqual(registry.copies,[]);self.assertEqual(registry.auths,0)

    def test_copy_cannot_hide_changes_to_a_destination_that_was_already_correct(self):
        for mutation in ('changed','deleted'):
            with self.subTest(mutation=mutation):
                registry,manifest,_=self.fixture();selection=self.capture(registry,manifest)
                existing=pair.PLATFORM_NAMESPACE+'/'+pair.REPOSITORIES['run']+':v6.13.0-release'
                registry.copy(selection['roles']['run']['reference'],existing)
                registry.copies=[];registry.auths=0
                def concurrent(source,target):
                    registry.copy(source,target)
                    if mutation=='deleted':registry.tags.pop(existing,None)
                    else:
                        repo,_,_=pair.tag_reference(existing)
                        registry.manifests[repo+'@sha256:'+'f'*64]=b'unrelated concurrent image'
                        registry.tags[existing]=repo+'@sha256:'+'f'*64
                with self.assertRaises(ValueError):
                    pair.publish(selection,manifest,'a'*64,'b'*64,registry,concurrent,registry.authenticate,
                                 read_capabilities=synthetic_capabilities)
                self.assertTrue(registry.copies)

    def test_copy_that_changes_digest_cannot_emit_a_success_receipt(self):
        registry,manifest,_=self.fixture();selection=self.capture(registry,manifest)
        def bad(source,target):
            registry.copy(source,target);repo,_,_=pair.tag_reference(target);registry.manifests[repo+'@sha256:'+'f'*64]=b'bad';registry.tags[target]=repo+'@sha256:'+'f'*64
        with self.assertRaises(ValueError):pair.publish(selection,manifest,'a'*64,'b'*64,registry,bad,registry.authenticate,read_capabilities=synthetic_capabilities)


if __name__=='__main__':unittest.main()
