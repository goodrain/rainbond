"""Small real OCI bytes and synthetic API records; never platform evidence."""
import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import types
import unittest
import zipfile
from unittest.mock import patch

import baseline_sourcebuild as source


def raw(value): return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
def sha(value): return hashlib.sha256(value).hexdigest()


class Materials:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.template = (source.ROOT/'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in').read_bytes()
        self.candidate = 'a' * 40
        self.producer = {'repository': 'goodrain/rainbond', 'run_id': 17, 'attempt': 2,
                         'source_sha': self.candidate, 'workflow_path': '.github/workflows/baseline-materials.yml'}
        self.env = {'GITHUB_REPOSITORY': 'goodrain/rainbond', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                    'GITHUB_REF': 'refs/heads/main', 'GITHUB_SHA': self.candidate,
                    'GITHUB_WORKFLOW_SHA': self.candidate, 'GITHUB_RUN_ID': '22', 'GITHUB_RUN_ATTEMPT': '1',
                    'OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS': self.producer['workflow_path']}
        self.expected = {'source_commits': {'rainbond': self.candidate}}
        self.records = {'run': {'id': 17, 'run_attempt': 2, 'head_sha': self.candidate,
            'path': self.producer['workflow_path'], 'repository': {'full_name': 'goodrain/rainbond'},
            'head_branch': 'main', 'event': 'workflow_dispatch', 'status': 'completed', 'conclusion': 'success'},
            'jobs': [{'id': 91, 'run_id': 17, 'run_attempt': 2, 'status': 'completed', 'conclusion': 'success'}]}
        self.blobs = {}; self.roots = []; images = {}
        for role, name in [('buildkit', source.BUILDKIT), ('app-base', 'docker.io/library/python:3.11-slim')]:
            config = self.blob(raw({'os': 'linux', 'architecture': 'amd64', 'rootfs': {'type': 'layers', 'diff_ids': []}}), source.CONFIG)
            layer = self.blob(b'synthetic-' + role.encode(), source.LAYER)
            manifest = self.blob(raw({'schemaVersion': 2, 'mediaType': source.IMAGE,
                                     'config': config, 'layers': [layer]}), source.IMAGE)
            manifest['annotations'] = {'org.opencontainers.image.ref.name': name, 'io.containerd.image.name': name}
            self.roots.append(manifest)
            images[role] = {'reference': name + '@' + manifest['digest'],
                            'native_manifest_digest': manifest['digest'], 'config_digest': config['digest']}
            if role == 'buildkit': images[role]['configured_reference'] = name
        self.archive = self.root/'original.tar'; self.pack()
        self.profile = {'schema_version': 1, 'kind': 'rainbond-official612-sourcebuild-materials', 'complete': True,
            'core_commit': source.BASELINE, 'architecture': 'amd64', 'strategy': 'dockerfile',
            'producer': self.producer, 'job_id': 91, 'folder_inventory_sha256': '0'*64,
            'sdk_inventory_sha256': None, 'images': images, 'archives': []}
        self.refresh()
        self.downloads = []
        self.reader = types.SimpleNamespace(records=lambda producer: copy.deepcopy(self.records))
        self.helpers = types.SimpleNamespace(artifact_metadata=types.SimpleNamespace(read=self.read),
            original_job=self.original_job, download_binary=self.download)

    def blob(self, body, media):
        digest = 'sha256:' + sha(body); self.blobs[digest] = body
        return {'mediaType': media, 'digest': digest, 'size': len(body)}

    def pack(self, extras=()):
        with tarfile.open(self.archive, 'w') as archive:
            entries = [('oci-layout', raw({'imageLayoutVersion': '1.0.0'})),
                       ('index.json', raw({'schemaVersion': 2, 'manifests': self.roots}))]
            entries += [('blobs/sha256/' + key[7:], body) for key, body in self.blobs.items()]
            for name, body in entries:
                entry = tarfile.TarInfo(name); entry.size = len(body)
                archive.addfile(entry, io.BytesIO(body))
            for entry in extras: archive.addfile(entry, io.BytesIO(b'x') if entry.isreg() else None)

    def ref(self, file, body):
        return {'kind': 'github_artifact', 'repository': 'goodrain/rainbond', 'run_id': 17, 'attempt': 2,
                'artifact_id': 20 if file == 'sourcebuild.json' else 19,
                'name': 'official612-sourcebuild-profile-amd64' if file == 'sourcebuild.json' else 'official612-sourcebuild-images-amd64', 'file': file, 'sha256': sha(body), 'size': len(body)}

    def refresh(self):
        ref = self.ref('images.tar', self.archive.read_bytes())
        self.profile['archives'] = [{'archive_ref': ref, 'sha256': ref['sha256'], 'size': ref['size']}]
        inventory = {ref['file']: {'sha256': ref['sha256'], 'size': ref['size']}}
        self.profile['folder_inventory_sha256'] = sha(raw(inventory))
        app_base = self.profile['images']['app-base']['reference']
        self.profile['recipe'] = {'template_path': 'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in',
            'template_sha256': sha(self.template), 'app_base_reference': app_base,
            'original_dockerfile_sha256': sha(self.template.replace(b'@@APP_BASE@@', app_base.encode()))}

    def read(self, reader, reference): return raw(self.profile)
    def original_job(self, row, reader):
        self.assert_row = row
        source.c.validate_jobs(reader.records(row['producer']), row['producer'], {'assets': row['job_id']}, final_parent=True)
    def download(self, reference, destination, reader):
        self.downloads.append(reference); shutil.copyfile(self.archive, destination)

    def run(self, **kwargs):
        reference = self.ref('sourcebuild.json', raw(self.profile))
        old = ('fs.StringVar(&cc.BuildKitImage, "buildkit-image", "' + source.BUILDKIT + '", "default")').encode()
        with patch.object(source, '_baseline_source', return_value=old), patch.object(source, '_recipe_source', return_value=self.template, create=True):
            return source.materialize(source.offline_wire.encode_ref(reference), self.expected, 'amd64',
                                      self.root/'result', self.env, reader=self.reader, assets_helper=self.helpers, **kwargs)


class BaselineSourcebuildTests(unittest.TestCase):
    # capability_id: rainbond.upgrade-validation.baseline-sourcebuild-closure
    def test_default_real_resolver_cache_stays_outside_source_and_is_removed(self):
        for transport_failed in (False, True):
            with self.subTest(transport_failed=transport_failed), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                checkout = fixture.root/'checkout'; checkout.mkdir()
                reference = fixture.ref('sourcebuild.json', raw(fixture.profile))
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, 'w') as archive:
                    archive.writestr(reference['file'], raw(fixture.profile))
                body = stream.getvalue()
                def api(reader, path):
                    if path.endswith('/actions/artifacts/20'):
                        return {'id': 20, 'name': reference['name'], 'expired': False,
                                'workflow_run': {'id': 17, 'head_sha': fixture.candidate},
                                'size_in_bytes': len(body), 'digest': 'sha256:'+sha(body)}
                    if path.endswith('/20/zip'):
                        return {'redirect': 'https://fixture.actions.githubusercontent.com/archive.zip'}
                    if '/jobs?' in path: return {'jobs': copy.deepcopy(fixture.records['jobs'])}
                    return copy.deepcopy(fixture.records['run'])
                def public(reader, url, limit):
                    if transport_failed: raise ValueError('fixture transport failed')
                    return body
                fixture.helpers.artifact_metadata.read = lambda reader, ref: reader.read(ref)
                old = ('fs.StringVar(&cc.BuildKitImage, "buildkit-image", "'+source.BUILDKIT+'", "default")').encode()
                before = set(fixture.root.iterdir())
                with patch.object(source, 'ROOT', checkout), patch.object(source, '_baseline_source', return_value=old), \
                     patch.object(source, '_recipe_source', return_value=fixture.template), \
                     patch.object(source.offline_inputs.Resolver, 'api', api), patch.object(source.offline_inputs.Resolver, 'public', public):
                    invoke = lambda: source.materialize(source.offline_wire.encode_ref(reference), fixture.expected,
                        'amd64', fixture.root/'result', fixture.env, assets_helper=fixture.helpers)
                    if transport_failed:
                        with self.assertRaises(ValueError): invoke()
                    else:
                        self.assertTrue(invoke()['complete'])
                self.assertEqual(list(checkout.iterdir()), [])
                self.assertEqual(set(fixture.root.iterdir())-before, set() if transport_failed else {fixture.root/'result'})

    def test_original_small_oci_materializes_and_binds_original_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Materials(directory); result = fixture.run()
            self.assertTrue(result['complete']); self.assertTrue(result['closure_only'])
            self.assertFalse(result['platform_deployed']); self.assertEqual(result['baseline_core_sha'], source.BASELINE)
            self.assertEqual(Path(result['receipt_path']).read_bytes(), raw(fixture.profile))
            self.assertEqual(result['receipt_sha256'], sha(raw(fixture.profile)))
            self.assertEqual(result['original_profile'], fixture.profile)
            self.assertEqual(result['recipe'], fixture.profile['recipe'])
            self.assertEqual(result['buildkit']['configured_reference'], source.BUILDKIT)
            self.assertEqual(result['folder_inventory_sha256'], fixture.profile['folder_inventory_sha256'])
            self.assertEqual(len(fixture.downloads), 1)
            self.assertEqual(result['archives'][0]['archive_ref'], fixture.profile['archives'][0]['archive_ref'])
            self.assertNotIn('source_receipt_ref', fixture.assert_row)
            self.assertNotEqual(result['archives'][0]['archive_ref']['artifact_id'], fixture.ref('sourcebuild.json', raw(fixture.profile))['artifact_id'])

    def test_two_phase_profile_rejects_archive_artifact_drift_and_self_reference(self):
        for which in ('coartifact', 'archive-name', 'archive-id', 'archive-run', 'archive-attempt', 'failed-job'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                first = fixture.profile['archives'][0]
                second = copy.deepcopy(first); second['archive_ref']['file'] = 'second.tar'
                fixture.profile['archives'].append(second)
                if which == 'coartifact': first['archive_ref']['artifact_id'] = 20
                elif which == 'archive-name': second['archive_ref']['name'] = 'another-original-images'
                elif which == 'archive-id': second['archive_ref']['artifact_id'] = 21
                elif which == 'archive-run': second['archive_ref']['run_id'] = 18
                elif which == 'archive-attempt': second['archive_ref']['attempt'] = 3
                else: fixture.records['jobs'][0]['conclusion'] = 'failure'
                with self.assertRaises(source.Blocked): fixture.run()
                self.assertEqual(fixture.downloads, [])

    def test_recipe_is_required_and_binds_exact_path_raw_template_base_and_render(self):
        for which in ('missing', 'path', 'template-hash', 'base-reference', 'render-hash', 'extra-field'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory); recipe = fixture.profile['recipe']
                if which == 'missing': del fixture.profile['recipe']
                elif which == 'path': recipe['template_path'] = 'hack/upgrade-validation/fixtures/other.Dockerfile.in'
                elif which == 'template-hash': recipe['template_sha256'] = 'f'*64
                elif which == 'base-reference': recipe['app_base_reference'] = 'example.test/other@sha256:'+'f'*64
                elif which == 'render-hash': recipe['original_dockerfile_sha256'] = 'f'*64
                else: recipe['unreviewed'] = True
                with self.assertRaises(source.Blocked): fixture.run()
                self.assertEqual(fixture.downloads, [])

    def test_recipe_requires_one_exact_from_token_and_no_other_placeholders(self):
        templates = (b'FROM python:latest\n', b'FROM @@APP_BASE@@ AS base\n', b'FROM @@APP_BASE@@\nFROM other:latest\n',
                     b'FROM @@APP_BASE@@\nRUN echo @@OTHER@@\n', b'FROM @@APP_BASE@@\nRUN echo @@APP_BASE@@\n')
        for template in templates:
            with self.subTest(template=template), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory); fixture.template = template; fixture.refresh()
                with self.assertRaises(source.Blocked): fixture.run()
                self.assertEqual(fixture.downloads, [])

    def test_recipe_source_must_match_exact_candidate_blob_and_reject_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); path = root/'hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in'
            path.parent.mkdir(parents=True); body = b'FROM @@APP_BASE@@\nENTRYPOINT []\n'; path.write_bytes(body)
            with patch.object(source, 'ROOT', root), patch.object(source.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0, stdout=body)) as run:
                self.assertEqual(source._recipe_source('a'*40), body)
                self.assertIn('a'*40+':hack/upgrade-validation/fixtures/controlled-612.Dockerfile.in', run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs['env']['GIT_NO_LAZY_FETCH'], '1')
                path.write_bytes(body+b'RUN changed\n')
                with self.assertRaises(source.Blocked): source._recipe_source('a'*40)
                path.unlink(); path.symlink_to(root/'untrusted')
                with self.assertRaises(source.Blocked): source._recipe_source('a'*40)

    def test_tampered_blob_fails_even_with_updated_whole_archive_sha(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Materials(directory); key = next(iter(fixture.blobs))
            fixture.blobs[key] = b'x' * len(fixture.blobs[key]); fixture.pack(); fixture.refresh()
            with self.assertRaises(source.Blocked): fixture.run()
            self.assertEqual(list((fixture.root/'result').iterdir()), [])

    def test_wrong_native_config_or_manifest_pin_is_rejected(self):
        for which in ('architecture', 'native', 'config', 'default', 'inventory'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                if which == 'architecture': fixture.profile['architecture'] = 'arm64'
                elif which == 'native': fixture.profile['images']['buildkit']['native_manifest_digest'] = 'sha256:'+'f'*64
                elif which == 'config': fixture.profile['images']['app-base']['config_digest'] = 'sha256:'+'f'*64
                elif which == 'default': fixture.profile['images']['buildkit']['configured_reference'] = 'example.test/buildkit:v0.12.0'
                else: fixture.profile['folder_inventory_sha256'] = 'f'*64
                with self.assertRaises(source.Blocked): fixture.run()

    def test_actual_config_wrong_architecture_cannot_pass_claimed_amd64(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Materials(directory)
            config = fixture.blob(raw({'os': 'linux', 'architecture': 'arm64'}), source.CONFIG)
            image = fixture.blob(raw({'schemaVersion': 2, 'mediaType': source.IMAGE, 'config': config, 'layers': []}), source.IMAGE)
            image['annotations'] = fixture.roots[0]['annotations']; fixture.roots[0] = image
            fixture.profile['images']['buildkit'].update(reference=source.BUILDKIT+'@'+image['digest'],
                native_manifest_digest=image['digest'], config_digest=config['digest'])
            fixture.pack(); fixture.refresh()
            with self.assertRaises(source.Blocked): fixture.run()

    def test_native_selected_from_complete_index_and_real_arm64_config(self):
        for architecture in ('amd64', 'arm64'):
            with self.subTest(architecture=architecture), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                if architecture == 'arm64':
                    fixture.blobs = {}; fixture.roots = []
                    for role, profile in fixture.profile['images'].items():
                        config = fixture.blob(raw({'os': 'linux', 'architecture': 'arm64'}), source.CONFIG)
                        manifest = fixture.blob(raw({'schemaVersion': 2, 'mediaType': source.IMAGE,
                            'config': config, 'layers': []}), source.IMAGE)
                        name = profile['reference'].split('@')[0]
                        manifest['annotations'] = {'org.opencontainers.image.ref.name': name}
                        fixture.roots.append(manifest)
                        profile.update(reference=name+'@'+manifest['digest'], native_manifest_digest=manifest['digest'], config_digest=config['digest'])
                    # Keep role roots distinct even where configs/layer sets coincide.
                    app = fixture.roots[1]
                    body = json.loads(fixture.blobs[app['digest']]); body['annotations'] = {'role': 'app-base'}
                    app = fixture.blob(raw(body), source.IMAGE); app['annotations'] = fixture.roots[1]['annotations']; fixture.roots[1] = app
                    profile = fixture.profile['images']['app-base']; profile.update(reference=profile['reference'].split('@')[0]+'@'+app['digest'],native_manifest_digest=app['digest'])
                    fixture.profile['architecture'] = architecture
                native = copy.deepcopy(fixture.roots[0]); annotations = native.pop('annotations')
                native['platform'] = {'os': 'linux', 'architecture': architecture}
                index = fixture.blob(raw({'schemaVersion': 2, 'mediaType': sorted(source.INDEX_TYPES)[0], 'manifests': [native]}), sorted(source.INDEX_TYPES)[0])
                index['annotations'] = annotations; fixture.roots[0] = index
                fixture.profile['images']['buildkit']['reference'] = source.BUILDKIT+'@'+index['digest']
                fixture.pack(); fixture.refresh()
                reference = fixture.ref('sourcebuild.json', raw(fixture.profile))
                old = ('BuildKitImage, "buildkit-image", "'+source.BUILDKIT+'"').encode()
                with patch.object(source, '_baseline_source', return_value=old), patch.object(source, '_recipe_source', return_value=fixture.template, create=True):
                    result = source.materialize(source.offline_wire.encode_ref(reference), fixture.expected, architecture,
                        fixture.root/'result', fixture.env, reader=fixture.reader, assets_helper=fixture.helpers)
                self.assertTrue(result['complete'])
                self.assertIn(index['digest'], result['buildkit']['digests'])
                self.assertIn(native['digest'], result['buildkit']['digests'])

    def test_transport_truncation_and_wrong_import_name_are_rejected(self):
        for which in ('receipt', 'archive', 'import-name', 'missing-layer', 'descriptor-size'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                if which == 'receipt': fixture.helpers.artifact_metadata.read = lambda *args: b'{}'
                elif which == 'archive':
                    def bad_download(reference, target, reader): Path(target).write_bytes(b'truncated')
                    fixture.helpers.download_binary = bad_download
                elif which == 'import-name': fixture.roots[0]['annotations']['io.containerd.image.name'] = 'example.test/other:v1'
                elif which == 'missing-layer':
                    body = json.loads(fixture.blobs[fixture.roots[0]['digest']]); del fixture.blobs[body['layers'][0]['digest']]
                else: fixture.roots[0]['size'] += 1
                if which not in ('receipt', 'archive'): fixture.pack(); fixture.refresh()
                with self.assertRaises(source.Blocked): fixture.run()

    def test_provenance_caller_allowlist_and_original_success_fail_closed(self):
        for which in ('caller', 'caller_attempt', 'caller_self', 'allowlist', 'source', 'branch', 'job', 'run', 'artifact', 'attempt', 'job_boolean', 'test_only'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                if which == 'caller': fixture.env['GITHUB_SHA'] = 'b'*40
                elif which == 'caller_attempt': fixture.env['GITHUB_RUN_ATTEMPT'] = '0'
                elif which == 'caller_self': fixture.env.update(GITHUB_RUN_ID='17', GITHUB_RUN_ATTEMPT='2')
                elif which == 'allowlist': fixture.env.pop('OFFLINE_ACCEPTANCE_BASELINE_SOURCE_WORKFLOWS')
                elif which == 'source': fixture.profile['producer']['source_sha'] = 'b'*40
                elif which == 'branch': fixture.records['run']['head_branch'] = 'unreviewed'
                elif which == 'job': fixture.records['jobs'][0]['conclusion'] = 'failure'
                elif which == 'run': fixture.records['run']['conclusion'] = 'failure'
                elif which == 'artifact': fixture.profile['archives'][0]['archive_ref']['artifact_id'] += 1
                elif which == 'attempt': fixture.profile['archives'][0]['archive_ref']['attempt'] += 1
                elif which == 'job_boolean': fixture.profile['job_id'] = True
                else: fixture.profile['test_only'] = True
                with self.assertRaises(source.Blocked): fixture.run()
                self.assertEqual(fixture.downloads, [])

    def test_links_traversal_duplicates_and_unreferenced_blobs_rejected(self):
        for which in ('symlink', 'hardlink', 'traversal', 'duplicate', 'extra'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                entry = tarfile.TarInfo('bad'); entry.size = 0
                if which == 'symlink': entry.type = tarfile.SYMTYPE; entry.linkname = 'index.json'
                elif which == 'hardlink': entry.type = tarfile.LNKTYPE; entry.linkname = 'index.json'
                elif which == 'traversal': entry.name = '../outside'
                elif which == 'duplicate': entry.name = 'index.json'
                else: fixture.blob(b'unreferenced-blob', source.LAYER)
                fixture.pack(() if which == 'extra' else [entry]); fixture.refresh()
                with self.assertRaises(source.Blocked): fixture.run()

    def test_metadata_download_and_source_exceptions_are_sanitized(self):
        for which in ('read', 'download', 'source'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                def fail(*args, **kwargs): raise RuntimeError('private-auth-fixture-not-for-evidence')
                if which == 'read': fixture.helpers.artifact_metadata.read = fail
                elif which == 'download': fixture.helpers.download_binary = fail
                else: fixture.expected['source_commits']['rainbond'] = None
                with self.assertRaises(source.Blocked) as error: fixture.run()
                self.assertNotIn('private-auth-fixture', str(error.exception))

    def test_raw_pax_header_and_hidden_trailing_member_are_rejected(self):
        for which in ('pax', 'trailing'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                if which == 'pax':
                    entry = tarfile.TarInfo('extended'); entry.type = tarfile.XHDTYPE
                    entry.size = source.MAX_ARCHIVE
                    fixture.archive.write_bytes(entry.tobuf() + bytes(1024))
                else:
                    with fixture.archive.open('ab') as stream: stream.write(b'hidden')
                fixture.refresh()
                with self.assertRaises(source.Blocked): fixture.run()

    def test_graph_metadata_budget_is_cumulative(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Materials(directory)
            with patch.object(source, 'MAX_GRAPH_METADATA', 20):
                with self.assertRaises(source.Blocked): fixture.run()

    def test_production_metadata_requires_canonical_bounded_helper(self):
        with patch.object(source, '_path', return_value=Path('/nonexistent-baseline-helper')):
            with self.assertRaisesRegex(source.Blocked, 'canonical sourcebuild asset helper unavailable'):
                source._assets_helper()

    def test_fixed_local_source_lookup_is_offline_and_failure_is_sanitized(self):
        body = ('BuildKitImage, "buildkit-image", "'+source.BUILDKIT+'"').encode()
        with patch.object(source.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0, stdout=body)) as run:
            self.assertEqual(source._baseline_source(), body)
            self.assertEqual(run.call_args.kwargs['env']['GIT_NO_LAZY_FETCH'], '1')
            self.assertIn('--no-replace-objects', run.call_args.args[0])
            self.assertIn(source.BASELINE+':'+source.SOURCE_PATH, run.call_args.args[0])
        with patch.object(source.subprocess, 'run', return_value=types.SimpleNamespace(returncode=1, stdout=b'private-fixture')):
            with self.assertRaisesRegex(source.Blocked, 'fixed official 6.12 source object unavailable'): source._baseline_source()

    def test_canonical_helper_requires_bounded_metadata_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory).resolve()/'assets.py'
            module.write_text('import types\nartifact_metadata=types.SimpleNamespace(read=lambda *args: b"fixture")\n'
                              'original_job=lambda *args: None\ndownload_binary=lambda *args: None\n')
            with patch.object(source, '_path', return_value=module):
                self.assertTrue(callable(source._assets_helper().artifact_metadata.read))
            module.write_text('original_job=lambda *args: None\ndownload_binary=lambda *args: None\n')
            with patch.object(source, '_path', return_value=module):
                with self.assertRaisesRegex(source.Blocked, 'canonical bounded sourcebuild asset helper unavailable'): source._assets_helper()

    def test_existing_empty_output_and_cleanup_failure_are_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Materials(directory); (fixture.root/'result').mkdir()
            self.assertTrue(fixture.run()['complete'])
        with tempfile.TemporaryDirectory() as directory:
            fixture = Materials(directory)
            def fail(reference, destination, reader):
                Path(destination).write_bytes(b'partial'); raise RuntimeError('private-transport-detail')
            fixture.helpers.download_binary = fail
            with patch.object(Path, 'unlink', side_effect=OSError('private-file-detail')):
                with self.assertRaisesRegex(source.Blocked, 'baseline sourcebuild owned-output cleanup failed'):
                    fixture.run()

    def test_output_links_and_nonempty_directory_are_rejected(self):
        for which in ('symlink', 'nonempty'):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as directory:
                fixture = Materials(directory)
                if which == 'symlink': (fixture.root/'result').symlink_to(fixture.root, target_is_directory=True)
                else: (fixture.root/'result').mkdir(); (fixture.root/'result'/'keep').write_text('keep')
                with self.assertRaises(source.Blocked): fixture.run()
                self.assertTrue(fixture.archive.is_file())


if __name__ == '__main__': unittest.main()
