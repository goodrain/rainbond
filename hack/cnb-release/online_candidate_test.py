"""A release candidate requires fresh public bytes and its exact new source lock."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import buildkit_proof
import hosted
from hosted_test import native_result
import inventory
import online
import release
import selectable_smoke
import selectable_smoke_test as selectable_fixtures


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def fixture():
    lock = {'schema_version': 1, 'release': 'v6.13.0-release', 'registry': 'docker.io/rainbond',
            'public_base': 'https://cdn.example.com/cnb',
            'sources': {'builder': {'commit': 'b' * 40}},
            'preparer_sha256': release.preparer_hashes(),
            'worker_sha256': buildkit_proof.source_hashes(Path(__file__).resolve().parents[2])}
    lock['snapshot'] = release.snapshot_id(lock)
    lock_hash = online.sha(canonical(lock))
    manifest = selectable_fixtures.SelectableSmokeTests().manifest()
    manifest.update(schema_version=1, release=lock['release'], snapshot=lock['snapshot'],
                    lock_sha256=lock_hash, sources=copy.deepcopy(lock['sources']),
                    worker_sha256=copy.deepcopy(lock['worker_sha256']), buildpacks=[], nginx_buildpack_version='1.4.0',
                    packages=[], offline_evidence={'current_images_archived': False},
                    dependency_mirror=lock['public_base'] + '/releases/' + lock['snapshot'] + '/dependencies')
    bodies = {}; registry = {}
    for artifact in manifest['artifacts']:
        raw = artifact['path'].encode(); bodies[manifest['dependency_mirror'] + '/' + artifact['path']] = raw
        artifact['sha256'] = online.sha(raw); artifact['checksum'] = 'sha256:' + online.sha(raw)
    repositories = {'builder': 'ubuntu-noble-builder', 'run': 'ubuntu-noble-run', 'php_builder': 'builder-jammy-full',
                    'php_run': 'run-jammy-full', 'buildkit': 'buildkit'}
    manifest['image_architectures']['buildkit'] = ['amd64', 'arm64']
    for role, repository in repositories.items():
        tag = lock['registry'] + '/' + repository + ':6.13.0-cnb.' + lock['snapshot'] + '.500.1'
        rows = []
        for arch in manifest['image_architectures'][role]:
            config = canonical({'architecture': arch, 'os': 'linux'})
            child = canonical({'schemaVersion': 2, 'config': {'digest': 'sha256:' + online.sha(config)}, 'layers': []})
            registry[('blob', tag.rsplit(':', 1)[0] + '@sha256:' + online.sha(config))] = config
            registry[('manifest', tag + '@sha256:' + online.sha(child))] = child
            rows.append({'digest': 'sha256:' + online.sha(child), 'size': len(child),
                         'platform': {'os': 'linux', 'architecture': arch}})
        index = canonical({'schemaVersion': 2, 'manifests': rows})
        reference = tag + '@sha256:' + online.sha(index)
        registry[('manifest', reference)] = index; manifest['images'][role] = reference
    manifest['buildkit'] = {'image': manifest['images']['buildkit'],
                           'kind_image': 'docker.io/kindest/node:v1.30.4@sha256:' + 'd' * 64}
    return json.loads(json.dumps(manifest, sort_keys=True)), lock, lock_hash, bodies, lambda *args: registry[args]


def dependency_part(manifest,base_sha,arch):
    name='cnb-packages-'+arch+'.tar.gz';checksum=online.sha(('actual tiny package fixture '+arch).encode())
    catalog=online.sha(('actual tiny resource catalog '+arch).encode());public=manifest['dependency_mirror'].removesuffix('/dependencies')
    return {'base_manifest_sha256':base_sha,'artifacts':[copy.deepcopy(row)for row in manifest['artifacts']if arch in row['architectures']],
        'package':{'name':name,'architecture':arch,'kind':'dependencies','sha256':checksum,'size':123,
                   'url':public+'/packages/'+checksum+'/'+name},
        'raw_resource_receipt':{'architecture':arch,'sha256':catalog,'size':456,'url':public+'/resources/'+catalog+'/raw-resources.json'}}


def receipt(manifest, arch):
    plan = selectable_smoke.matrix(manifest, arch)
    return {'complete': True, 'cases': len(plan['cases']), 'unsupported': plan['unsupported'],
            'manifest_identity_sha256': selectable_smoke.manifest_identity(manifest),
            'supported_ui_choices': len({(c['language'], c['requested_version']) for c in plan['cases']}),
            'plan_sha256': online.sha(selectable_smoke.canonical(plan)),
            'input_manifest_sha256': 'a' * 64, 'result_sha256': 'b' * 64}


# capability_id: rainbond.release.cnb-online-candidate
class OnlineCandidateTests(unittest.TestCase):
    def capture(self):
        manifest, lock, lock_hash, bodies, query = fixture()
        with patch.object(inventory, '_safe_open', side_effect=lambda request, **kw: io.BytesIO(bodies[request.full_url])):
            result = online.capture_candidate(manifest, 'c' * 64, inventory, query, lock, lock_hash)
        return result, lock, lock_hash

    def accepted(self):
        manifest, lock, lock_hash = self.capture()
        values = {arch: receipt(manifest, arch) for arch in ('amd64', 'arm64')}
        manifest['smoke_architectures'] = ['amd64', 'arm64']
        manifest['buildkit_smoke'] = {a: native_result(manifest, a)['buildkit_smoke'][a] for a in ('amd64', 'arm64')}
        manifest['all_version_smoke'] = values
        manifest['online_readiness']['state'] = 'native_verified'
        return manifest, lock, lock_hash

    def test_new_candidate_captures_bytes_and_remains_pending_until_both_native_acceptances(self):
        manifest, lock, lock_hash = self.capture(); ready = manifest['online_readiness']
        self.assertEqual((ready['schema_version'], ready['purpose'], ready['test_only']), (2, 'release_candidate', False))
        self.assertEqual(ready['lock_sha256'], lock_hash)
        self.assertEqual(ready['build_id'], '500.1')
        self.assertTrue(online.verify_candidate(manifest, inventory, buildkit_proof, lock, lock_hash, require_native=False))
        with self.assertRaises(ValueError): online.verify_candidate(manifest, inventory, buildkit_proof, lock, lock_hash)
        with self.assertRaises(ValueError): online.verify(manifest, inventory, buildkit_proof, require_native=False)

    def test_legacy_capture_retains_its_test_only_contract_and_cannot_pass_candidate_verification(self):
        base, lock, lock_hash, bodies, query = fixture()
        with patch.object(inventory, '_safe_open', side_effect=lambda request, **kw: io.BytesIO(bodies[request.full_url])):
            legacy = online.capture(base, 'c' * 64, inventory, query)
        self.assertTrue(legacy['online_readiness']['test_only'])
        self.assertTrue(online.verify(legacy, inventory, buildkit_proof, require_native=False))
        with self.assertRaises(ValueError): online.verify_candidate(legacy, inventory, buildkit_proof, lock, lock_hash, require_native=False)

    def test_recovery_old_release_or_wrong_lock_and_role_stop_before_network(self):
        for change in ('recovery', 'delivery', 'v0', 'dev', 'old-tag', 'snapshot', 'hash', 'source', 'role', 'attempt', 'mirror', 'worker', 'preparer', 'accepted', 'generated'):
            manifest, lock, lock_hash, _, _ = fixture(); query = Mock()
            if change == 'recovery': manifest['test_recovery'] = {'test_only': True}
            elif change == 'delivery': manifest['delivery_generation'] = {'test_only': True}
            elif change == 'v0': manifest['release'] = lock['release'] = 'v0.0.0-release'
            elif change == 'dev': manifest['images']['builder'] = manifest['images']['builder'].replace('6.13.0-cnb.', 'dev-cnb-')
            elif change == 'old-tag': manifest['images']['builder'] = manifest['images']['builder'].replace('6.13.0-cnb.', '0.0.0-cnb.')
            elif change == 'snapshot': lock['snapshot'] = '0' * 16
            elif change == 'hash': lock_hash = '0' * 64
            elif change == 'source': manifest['sources'] = {}
            elif change == 'role': manifest['images']['builder'] = manifest['images']['run']
            elif change == 'attempt': manifest['images']['run'] = manifest['images']['run'].replace('.500.1@', '.500.2@')
            elif change == 'mirror': manifest['dependency_mirror'] = manifest['dependency_mirror'].replace(lock['snapshot'], '0' * 16)
            elif change == 'worker': manifest['worker_sha256'][buildkit_proof.WORKER_FILES[0]] = 'f' * 64
            elif change == 'preparer':
                lock['preparer_sha256']['online.py'] = 'f' * 64
                lock['snapshot'] = release.snapshot_id({k: v for k, v in lock.items() if k != 'snapshot'})
                manifest['snapshot'] = lock['snapshot']
            elif change == 'accepted': manifest['online_readiness'] = {'schema_version': 1, 'test_only': True}
            elif change == 'generated': manifest['generated_files'] = {'old.go': 'a' * 64}

            with self.subTest(change=change), self.assertRaises(ValueError):
                online.capture_candidate(manifest, 'c' * 64, inventory, query, lock, lock_hash)
            query.assert_not_called()

    def test_changed_public_resource_or_native_config_never_produces_candidate(self):
        for change in ('resource', 'config'):
            manifest, lock, lock_hash, bodies, query = fixture()
            if change == 'resource': bodies[next(iter(bodies))] = b'corrupted'
            else:
                original = query
                query = lambda *args: b'{"architecture":"other","os":"linux"}' if args[0] == 'blob' else original(*args)
            with self.subTest(change=change), patch.object(inventory, '_safe_open', side_effect=lambda request, **kw: io.BytesIO(bodies[request.full_url])):
                with self.assertRaises(ValueError): online.capture_candidate(manifest, 'c' * 64, inventory, query, lock, lock_hash)

    def test_candidate_native_and_all_version_receipts_remain_bound_after_source_finalization(self):
        manifest, lock, lock_hash = self.accepted()
        manifest['generated_files'] = {'util/constants/cnb_release_generated.go': 'a' * 64}
        manifest['console_generated_files'] = {'console/utils/cnb_build.py': 'b' * 64}
        self.assertTrue(online.verify_candidate(manifest, inventory, buildkit_proof, lock, lock_hash))
        for change in ('missing-native', 'worker', 'missing-versions', 'versions', 'marker', 'recovery', 'defaults', 'image'):
            value = copy.deepcopy(manifest)
            if change == 'missing-native': value['buildkit_smoke'].pop('arm64')
            elif change == 'worker': value['buildkit_smoke']['arm64']['worker_sha256'][buildkit_proof.WORKER_FILES[0]] = 'f' * 64
            elif change == 'missing-versions': value['all_version_smoke'].pop('arm64')
            elif change == 'versions': value['all_version_smoke']['arm64']['complete'] = False
            elif change == 'marker': value['online_readiness']['test_only'] = True
            elif change == 'recovery': value['test_recovery'] = {}
            elif change == 'defaults': value['languages']['dotnet'][0]['default'] = False; value['languages']['dotnet'][1]['default'] = True
            elif change == 'image': value['images']['builder'] = value['images']['builder'][:-1] + '0'
            with self.subTest(change=change), self.assertRaises(ValueError):
                online.verify_candidate(value, inventory, buildkit_proof, lock, lock_hash)

    def test_hosted_merge_requires_lock_for_candidate_and_validates_before_writing(self):
        manifest, lock, lock_hash = self.capture()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve(); base = root / 'base.json'; results = root / 'results'; results.mkdir()
            release.write_json(base, manifest); lock_path = root / 'lock.json'; lock_path.write_bytes(canonical(lock))
            for arch in ('amd64', 'arm64'):
                value = native_result(manifest, arch); value['all_version_smoke'] = {arch: receipt(manifest, arch)}
                release.write_json(results / (arch + '.json'), value)
            args = SimpleNamespace(manifest=base, results_dir=results, output=root / 'merged.json', lock=lock_path)
            merged = hosted.merge_smoke(args)
            self.assertEqual(merged['online_readiness']['state'], 'native_verified')
            self.assertTrue(online.verify_candidate(merged, inventory, buildkit_proof, lock, lock_hash))
            args.output.unlink(); args.lock = None
            with self.assertRaises(ValueError): hosted.merge_smoke(args)
            self.assertFalse(args.output.exists())

    def test_hosted_assembly_fetches_every_fresh_role_and_dependency_and_never_writes_on_corruption(self):
        for corrupt in (False, True):
            manifest, lock, lock_hash, bodies, query = fixture()
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve(); base = root / 'base.json'; release.write_json(base, manifest)
                lock_path = root / 'lock.json'; lock_path.write_bytes(canonical(lock))
                parts = root / 'parts'; parts.mkdir()
                for arch in ('amd64', 'arm64'):
                    release.write_json(parts / (arch + '.json'),dependency_part(manifest,release.sha256(base),arch))
                if corrupt: bodies[next(iter(bodies))] = b'changed after resource part acceptance'
                args = SimpleNamespace(manifest=base, parts_dir=parts, output=root / 'result.json', lock=lock_path)
                def registry(command, **kwargs):
                    self.assertEqual(command[0], 'crane')
                    return SimpleNamespace(stdout=query(*command[1:]))
                with patch.object(hosted.subprocess, 'run', side_effect=registry), patch.object(
                        inventory, '_safe_open', side_effect=lambda request, **kw: io.BytesIO(bodies[request.full_url])):
                    if corrupt:
                        with self.assertRaises(ValueError): hosted.assemble_online(args)
                        self.assertFalse(args.output.exists())
                    else:
                        result = hosted.assemble_online(args)
                        self.assertEqual(result['online_readiness']['source_base_manifest_sha256'], release.sha256(base))
                        self.assertTrue(online.verify_candidate(result, inventory, buildkit_proof, lock, lock_hash,
                                                               require_native=False))
                        self.assertEqual(len(result['packages']),2)
                        self.assertEqual({row['kind']for row in result['packages']},{'dependencies'})
                        self.assertEqual(len(result['raw_resource_receipts']),2)
                        self.assertEqual(result['online_readiness']['sdk_package_catalog_sha256'],online.sha(canonical(result['packages'])))
                        self.assertEqual(json.loads(args.output.read_text()), result)

    # capability_id: rainbond.release.cnb-online-sdk-packages
    def test_normal_online_assembly_requires_two_exact_sdk_package_parts_and_raw_receipts(self):
        for mode in ('raw-only','base','missing-artifact','duplicate-arch','raw-missing','raw-arch','package-url','package-size','package-malformed','part-malformed'):
            manifest,lock,_,_,_=fixture()
            with self.subTest(mode=mode),tempfile.TemporaryDirectory()as directory:
                root=Path(directory);base=root/'base.json';release.write_json(base,manifest)
                lock_path=root/'lock.json';lock_path.write_bytes(canonical(lock));parts=root/'parts';parts.mkdir()
                for arch in ('amd64','arm64'):
                    part=dependency_part(manifest,release.sha256(base),arch)
                    if arch=='arm64':
                        if mode=='raw-only':part.pop('package')
                        if mode=='base':part['base_manifest_sha256']='0'*64
                        if mode=='missing-artifact':part['artifacts'].pop()
                        if mode=='duplicate-arch':part['package']['architecture']='amd64'
                        if mode=='raw-missing':part.pop('raw_resource_receipt')
                        if mode=='raw-arch':part['raw_resource_receipt']['architecture']='amd64'
                        if mode=='package-url':part['package']['url']=part['package']['url'].replace('/packages/','/unbound/')
                        if mode=='package-size':part['package']['size']=0
                        if mode=='package-malformed':part['package']=[]
                        if mode=='part-malformed':part=[]
                    release.write_json(parts/(arch+'.json'),part)
                args=SimpleNamespace(manifest=base,lock=lock_path,parts_dir=parts,output=root/'result.json')
                with patch.object(hosted.subprocess,'run')as registry,patch.object(inventory,'_safe_open')as public:
                    with self.assertRaises(ValueError):hosted.assemble_online(args)
                    registry.assert_not_called();public.assert_not_called()
                self.assertFalse(args.output.exists())

    # capability_id: rainbond.release.cnb-online-sdk-packages
    def test_online_sdk_catalog_is_anchored_and_legacy_raw_only_readiness_stays_readable(self):
        manifest,lock,lock_hash,bodies,query=fixture()
        parts=[dependency_part(manifest,'c'*64,arch)for arch in ('amd64','arm64')]
        manifest['packages']=[part['package']for part in parts]
        manifest['raw_resource_receipts']=[part['raw_resource_receipt']for part in parts]
        with patch.object(inventory,'_safe_open',side_effect=lambda request,**kw:io.BytesIO(bodies[request.full_url])):
            captured=online.capture_candidate(manifest,'c'*64,inventory,query,lock,lock_hash)
        self.assertTrue(online.verify_candidate(captured,inventory,buildkit_proof,lock,lock_hash,require_native=False))
        self.assertEqual(captured['online_readiness']['sdk_package_catalog_sha256'],online.sha(canonical(captured['packages'])))
        for mutation in ('hash','size','url','architecture','images-package','raw-receipt'):
            changed=copy.deepcopy(captured)
            if mutation=='hash':changed['online_readiness']['sdk_package_catalog_sha256']='0'*64
            if mutation=='size':changed['packages'][0]['size']+=1
            if mutation=='url':changed['packages'][0]['url']='https://cdn.example.com/unbound/package.tgz'
            if mutation=='architecture':changed['packages'][0]['architecture']='arm64'
            if mutation=='images-package':changed['packages'][0]['kind']='images'
            if mutation=='raw-receipt':changed['raw_resource_receipts'][0]['architecture']='arm64'
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):online.verify_candidate(changed,inventory,buildkit_proof,lock,lock_hash,require_native=False)
        legacy,legacy_lock,legacy_hash=self.capture()
        self.assertEqual(legacy['packages'],[])
        self.assertTrue(online.verify_candidate(legacy,inventory,buildkit_proof,legacy_lock,legacy_hash,require_native=False))

    def test_hosted_online_assembly_requires_explicit_lock_before_any_public_read(self):
        manifest, _, _ = self.capture()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve(); base = root / 'base.json'; release.write_json(base, manifest)
            args = SimpleNamespace(manifest=base, parts_dir=root / 'parts', output=root / 'result.json', lock=None)
            with patch.object(hosted, '_json_files') as parts, patch.object(hosted.subprocess, 'run') as query:
                with self.assertRaises(ValueError): hosted.assemble_online(args)
            parts.assert_not_called(); query.assert_not_called(); self.assertFalse(args.output.exists())


if __name__ == '__main__': unittest.main()
