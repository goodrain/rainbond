"""Final-stage formal publication, idempotency, conflict, and publication.json tests."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import yaml

import buildkit_proof
import capabilities
import formal_publish
import inventory
import online as online_module
import release
import sdk_binding
import selectable_smoke
from hosted_test import native_result
import selectable_smoke_test as selectable_fixtures

ROOT = Path(__file__).resolve().parents[2]
COMMIT = 'a' * 40


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def digest(raw):
    return 'sha256:' + sha(raw)


def fixture(
    *,
    online_mode=True,
    run_extra=False,
    builder_metadata_style='modern',
    standard_run_ref='docker.io/paketobuildpacks/ubuntu-noble-run:latest',
    run_lock_tag='0.0.167',
    cap_schema=3,
    edit_builder_cap=None,
    edit_builder_meta=None,
):
    lock = {
        'schema_version': 1,
        'release': 'v6.13.0-release',
        'registry': 'docker.io/rainbond',
        'public_base': 'https://cdn.example.com/cnb',
        'upstream_builder': {'version': '0.0.238'},
        'sources': {'builder': {'repository': 'goodrain/ubuntu-noble-builder', 'commit': 'b' * 40}},
        'preparer_sha256': release.preparer_hashes(),
        'worker_sha256': buildkit_proof.source_hashes(ROOT),
        'base': {'build': 'docker.io/paketobuildpacks/ubuntu-noble-build:0.0.167@sha256:' + 'a' * 64},
        'php': {'builder': 'docker.io/upstream/php:1.0@sha256:' + 'b' * 64, 'architectures': ['amd64']},
        'lifecycle': {'image': 'docker.io/upstream/lifecycle:1.0@sha256:' + 'c' * 64},
    }
    objects = {}
    tags = {}
    repo_tags = {}
    commands = []

    def image(repo, arches, labels_fn=None, extra=False):
        rows = []
        for arch in arches:
            labels = {} if labels_fn is None else labels_fn(arch)
            config = canonical({'os': 'linux', 'architecture': arch, 'config': {'Labels': labels}})
            objects[repo + '@' + digest(config)] = config
            child = canonical({
                'schemaVersion': 2,
                'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                'config': {
                    'mediaType': 'application/vnd.oci.image.config.v1+json',
                    'digest': digest(config),
                    'size': len(config),
                },
                'layers': [{'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip',
                            'digest': 'sha256:' + 'f' * 64, 'size': 1024}],
            })
            objects[repo + '@' + digest(child)] = child
            rows.append({
                'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                'digest': digest(child),
                'size': len(child),
                'platform': {'os': 'linux', 'architecture': arch},
            })
        if extra:
            for platform in ({'os': 'unknown', 'architecture': 'unknown'}, {'os': 'linux', 'architecture': 's390x'}):
                rows.append({
                    'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                    'digest': 'sha256:' + ('9' if platform['os'] == 'unknown' else '8') * 64,
                    'size': 123,
                    'platform': platform,
                })
        root = objects[repo + '@' + rows[0]['digest']] if len(rows) == 1 else canonical({
            'schemaVersion': 2,
            'mediaType': 'application/vnd.oci.image.index.v1+json',
            'manifests': rows,
        })
        objects[repo + '@' + digest(root)] = root
        return digest(root)

    run_checksum = image('docker.io/rainbond/ubuntu-noble-run', ['amd64', 'arm64'], extra=run_extra)
    php_run_checksum = image('docker.io/rainbond/run-jammy-full', ['amd64', 'arm64'])
    lock['base']['run'] = 'docker.io/paketobuildpacks/ubuntu-noble-run:' + run_lock_tag + '@' + run_checksum
    lock['php']['run'] = 'docker.io/upstream/php-run:1.0@' + php_run_checksum
    repo_tags['docker.io/paketobuildpacks/ubuntu-noble-run'] = ['latest', '0.0.166', '0.0.167', '0.0.168-rc.1']
    tags['docker.io/paketobuildpacks/ubuntu-noble-run:0.0.167'] = run_checksum
    tags['docker.io/paketobuildpacks/ubuntu-noble-run:0.0.166'] = 'sha256:' + '1' * 64

    lock['snapshot'] = sha(canonical(lock))[:16]
    raw_lock = canonical(lock)

    manifest = selectable_fixtures.SelectableSmokeTests().manifest()
    public_base = lock['public_base']
    mirror = public_base + '/releases/' + lock['snapshot'] + '/dependencies'
    manifest.update(
        schema_version=1,
        release=lock['release'],
        snapshot=lock['snapshot'],
        lock_sha256=sha(raw_lock),
        sources=copy.deepcopy(lock['sources']),
        worker_sha256=copy.deepcopy(lock['worker_sha256']),
        buildpacks=[{'id': 'paketo-buildpacks/bellsoft-liberica', 'version': '11.10.6', 'arch': arch}
                    for arch in ('amd64', 'arm64')],
        nginx_buildpack_version='1.4.0',
        dependency_mirror=mirror,
    )
    bodies = {}
    for item in manifest['artifacts']:
        raw = item['path'].encode()
        item['sha256'] = sha(raw)
        item['checksum'] = 'sha256:' + sha(raw)
        bodies[mirror + '/' + item['path']] = raw

    packages = []
    raw_receipts = []
    for arch in ('amd64', 'arm64'):
        pkg_name = 'cnb-packages-' + arch + '.tar.gz'
        pkg_sha = sha(('pkg-' + arch).encode())
        packages.append({
            'name': pkg_name, 'architecture': arch, 'kind': 'dependencies',
            'sha256': pkg_sha, 'size': 256,
            'url': public_base + '/releases/' + lock['snapshot'] + '/packages/' + pkg_sha + '/' + pkg_name,
        })
        rec_sha = sha(('raw-' + arch).encode())
        raw_receipts.append({
            'architecture': arch, 'sha256': rec_sha, 'size': 512,
            'url': public_base + '/releases/' + lock['snapshot'] + '/resources/' + rec_sha + '/raw-resources.json',
        })
    manifest['packages'] = packages
    manifest['raw_resource_receipts'] = raw_receipts

    manifest['image_architectures']['buildkit'] = ['amd64', 'arm64']
    role_repos = {
        'run': 'ubuntu-noble-run',
        'php_run': 'run-jammy-full',
        'buildkit': 'buildkit',
        'php_builder': 'builder-jammy-full',
        'builder': 'ubuntu-noble-builder',
    }
    for role, name in role_repos.items():
        repo = lock['registry'] + '/' + name
        tag = repo + ':6.13.0-cnb.' + lock['snapshot'] + '.500.1'
        if role == 'run':
            checksum = run_checksum
        elif role == 'php_run':
            checksum = php_run_checksum
        elif role in ('buildkit', 'php_builder'):
            checksum = image(repo, manifest['image_architectures'][role])
        else:
            def builder_labels(arch):
                if cap_schema == 3:
                    cap = {
                        'schema_version': 3,
                        'snapshot': lock['snapshot'],
                        'architecture': arch,
                        'languages': {
                            'java': [{'version': '17', 'default': True}],
                            'php': [{'version': '8.3', 'default': True}],
                        },
                    }
                else:
                    cap = {
                        'schema_version': 1,
                        'release': lock['release'],
                        'snapshot': lock['snapshot'],
                        'architecture': arch,
                        'languages': {'java': [{'version': '17', 'default': True}]},
                    }
                if edit_builder_cap:
                    edit_builder_cap(arch, cap)
                if builder_metadata_style == 'modern':
                    meta = {'images': [{'image': standard_run_ref}], 'lifecycle': {'version': '0.21.30'}}
                elif builder_metadata_style == 'legacy':
                    meta = {'stack': {'runImage': {'image': standard_run_ref}}, 'lifecycle': {'version': '0.21.30'}}
                else:
                    meta = {
                        'images': [{'image': standard_run_ref}],
                        'stack': {'runImage': {'image': standard_run_ref}},
                        'lifecycle': {'version': '0.21.30'},
                    }
                if edit_builder_meta:
                    edit_builder_meta(arch, meta)
                return {
                    capabilities.LABEL: canonical(cap).decode(),
                    'io.buildpacks.builder.metadata': canonical(meta).decode(),
                }
            checksum = image(repo, manifest['image_architectures'][role], labels_fn=builder_labels)
        tags[tag] = checksum
        manifest['images'][role] = tag + '@' + checksum

    manifest['buildkit'] = {
        'image': manifest['images']['buildkit'],
        'kind_image': 'docker.io/kindest/node:v1.30.4@sha256:' + 'd' * 64,
    }

    def query(args):
        commands.append(list(args))
        action, reference = args[1], args[-1]
        if action == 'ls':
            return ('\n'.join(repo_tags.get(reference, [])) + '\n').encode()
        if action == 'digest':
            if '@' not in reference and reference not in tags:
                raise formal_publish.MissingImage('absent fixture image: ' + reference)
            return (reference.split('@')[1] if '@' in reference else tags[reference]).encode()
        if action in ('manifest', 'blob'):
            repo, checksum = reference.split('@')
            return objects[repo.rsplit(':', 1)[0] + '@' + checksum]
        if action == 'copy':
            source_repo = args[2].split('@')[0].rsplit(':', 1)[0]
            target_repo = reference.rsplit(':', 1)[0]
            for key, value in list(objects.items()):
                if key.startswith(source_repo + '@'):
                    objects[target_repo + key[len(source_repo):]] = value
            tags[reference] = args[2].split('@')[1]
            return b''
        raise AssertionError('unexpected command: ' + str(args))

    if online_mode:
        manifest['offline_evidence'] = {'current_images_archived': False}
        with patch.object(inventory, '_safe_open', side_effect=lambda req, **kw: io.BytesIO(bodies[req.full_url])):
            manifest = online_module.capture_candidate(
                manifest, 'c' * 64, inventory, lambda kind, ref: query(['crane', kind, ref]), lock, sha(raw_lock)
            )
    manifest = json.loads(canonical(manifest))
    manifest['smoke_architectures'] = ['amd64', 'arm64']
    manifest['buildkit_smoke'] = {arch: native_result(manifest, arch)['buildkit_smoke'][arch] for arch in ('amd64', 'arm64')}
    manifest['all_version_smoke'] = {}
    for arch in ('amd64', 'arm64'):
        matrix = selectable_smoke.matrix(manifest, arch)
        manifest['all_version_smoke'][arch] = {
            'complete': True,
            'cases': len(matrix['cases']),
            'unsupported': matrix['unsupported'],
            'manifest_identity_sha256': selectable_smoke.manifest_identity(manifest),
            'supported_ui_choices': len({(row['language'], row['requested_version']) for row in matrix['cases']}),
            'plan_sha256': sha(selectable_smoke.canonical(matrix)),
            'input_manifest_sha256': 'a' * 64,
            'result_sha256': 'b' * 64,
        }
    if online_mode:
        manifest['online_readiness']['state'] = 'native_verified'
    manifest['generated_files'] = {'util/constants/cnb_release_generated.go': 'a' * 64}
    manifest['console_generated_files'] = {}
    return canonical(manifest), raw_lock, query, commands, tags, objects


# capability_id: rainbond.release.cnb-formal-publication
class FormalPublishTests(unittest.TestCase):
    def _publish(self, raw, lock, query, **overrides):
        uploaded = {}
        events = []

        def upload_obj(descriptor):
            url = descriptor['url']
            if url in uploaded and uploaded[url] != descriptor['body']:
                raise ValueError('conflicting CAS object upload')
            uploaded[url] = descriptor['body']
            events.append(('upload', url))
            return {'url': url, 'sha256': descriptor['sha256'], 'size': descriptor['size']}

        params = dict(
            expected_sha256=sha(raw),
            build_id='500.1',
            source_repository='goodrain/rainbond',
            source_commit=COMMIT,
            workflow_run_id='500',
            workflow_run_attempt=1,
            security_verified=True,
            query=query,
            authenticate_fn=lambda: events.append(('login',)),
            upload_object=upload_obj,
        )
        params.update(overrides)
        result = formal_publish.publish(raw, lock, **params)
        return result, uploaded, events

    def test_publishes_formal_upstream_version_tags_sdk_json_and_publication_json(self):
        for style in ('modern', 'legacy', 'both'):
            with self.subTest(style=style):
                raw, lock, query, commands, tags, _ = fixture(builder_metadata_style=style, run_extra=True)
                result, uploaded, events = self._publish(raw, lock, query)
                self.assertTrue(formal_publish.validate_publication(result))
                self.assertEqual(set(result), formal_publish.TOP_FIELDS)
                self.assertEqual(result['schema_version'], 1)
                self.assertEqual(result['kind'], 'rainbond-cnb-formal-publication')
                manifest = json.loads(raw)
                self.assertEqual(result['snapshot'], manifest['snapshot'])
                self.assertEqual(result['lock_sha256'], sha(lock))
                self.assertEqual(result['dependency_mirror'], manifest['dependency_mirror'])

                # Formal tags are pure upstream x.y.z; never latest, platform version, or -rainbond.N.
                self.assertEqual(result['builder']['version'], '0.0.238')
                self.assertEqual(result['builder']['tag'], '0.0.238')
                self.assertEqual(result['builder']['repository'], formal_publish.FORMAL_REGISTRY + '/ubuntu-noble-builder')
                self.assertEqual(result['builder']['digest'], manifest['images']['builder'].split('@')[1])
                self.assertEqual(result['builder']['architectures'], ['amd64', 'arm64'])

                self.assertEqual(result['run']['version'], '0.0.167')
                self.assertEqual(result['run']['tag'], '0.0.167')
                self.assertEqual(result['run']['repository'], formal_publish.FORMAL_REGISTRY + '/ubuntu-noble-run')
                self.assertEqual(result['run']['digest'], manifest['images']['run'].split('@')[1])
                self.assertEqual(result['run']['standard_metadata_ref'],
                                 'docker.io/paketobuildpacks/ubuntu-noble-run:latest')

                copies = [cmd for cmd in commands if cmd[1] == 'copy']
                self.assertEqual(len(copies), 2)
                # Pristine Run is published before Builder.
                self.assertEqual(copies[0][-1], formal_publish.FORMAL_REGISTRY + '/ubuntu-noble-run:0.0.167')
                self.assertEqual(copies[1][-1], formal_publish.FORMAL_REGISTRY + '/ubuntu-noble-builder:0.0.238')
                self.assertFalse(any(':latest' in cmd[-1] or 'rainbond' in cmd[-1].split(':')[-1] for cmd in copies))

                # Content-addressed manifest, sdk.json, and publication.json are uploaded in order.
                builder_hex = result['builder']['digest'][7:]
                public_base = 'https://cdn.example.com/cnb'
                expected_manifest_url = public_base + '/releases/' + manifest['snapshot'] + '/manifests/' + sha(raw) + '/cnb-release.json'
                expected_sdk_url = public_base + '/images/sha256/' + builder_hex + '/sdk.json'
                expected_pub_url = public_base + '/images/sha256/' + builder_hex + '/publication.json'
                self.assertEqual(result['sdk_binding']['manifest_url'], expected_manifest_url)
                self.assertEqual(result['sdk_binding']['manifest_sha256'], sha(raw))
                self.assertEqual(result['sdk_binding']['manifest_size'], len(raw))
                self.assertEqual(result['sdk_binding']['index_url'], expected_sdk_url)
                self.assertEqual(uploaded[expected_manifest_url], raw)
                self.assertEqual(sha(uploaded[expected_sdk_url]), result['sdk_binding']['index_sha256'])
                self.assertEqual(json.loads(uploaded[expected_pub_url]), result)
                self.assertEqual([e[1] for e in events if e[0] == 'upload'],
                                 [expected_manifest_url, expected_sdk_url, expected_pub_url])

    def test_resolves_floating_upstream_run_tag_to_matching_formal_version(self):
        raw, lock, query, _, _, _ = fixture(run_lock_tag='latest')
        result, _, _ = self._publish(raw, lock, query)
        self.assertEqual(result['run']['version'], '0.0.167')
        self.assertEqual(result['run']['tag'], '0.0.167')
        self.assertEqual(result['run']['standard_metadata_ref'],
                         'docker.io/paketobuildpacks/ubuntu-noble-run:latest')

    def test_idempotency_succeeds_without_overwrite_and_conflict_fails_before_writes(self):
        raw, lock, query, commands, tags, _ = fixture()
        first, _, _ = self._publish(raw, lock, query)
        commands.clear()
        second, _, _ = self._publish(raw, lock, query)
        self.assertEqual(second, first)
        self.assertEqual([cmd for cmd in commands if cmd[1] == 'copy'], [])

        for conflict_role, target in (
            ('run', formal_publish.FORMAL_REGISTRY + '/ubuntu-noble-run:0.0.167'),
            ('builder', formal_publish.FORMAL_REGISTRY + '/ubuntu-noble-builder:0.0.238'),
        ):
            with self.subTest(conflict_role=conflict_role):
                raw, lock, query, commands, tags, _ = fixture()
                tags[target] = 'sha256:' + '0' * 64
                commands.clear()
                with self.assertRaisesRegex(ValueError, 'refusing to overwrite'):
                    self._publish(raw, lock, query)
                self.assertEqual([cmd for cmd in commands if cmd[1] == 'copy'], [])

    def test_rejects_forbidden_tags_failed_gates_and_non_schema3_labels_before_auth(self):
        for bad_version in ('latest', 'v0.0.238', '0.0.238-rainbond.1', '6.13.0-release', '6.13.0-cnb.1'):
            with self.subTest(bad_version=bad_version):
                raw, lock, query, commands, _, _ = fixture()
                events = []
                with self.assertRaises(ValueError):
                    formal_publish.publish(
                        raw, lock,
                        expected_sha256=sha(raw), build_id='500.1',
                        source_repository='goodrain/rainbond', source_commit=COMMIT,
                        workflow_run_id='500', workflow_run_attempt=1,
                        builder_version=bad_version,
                        query=query,
                        authenticate_fn=lambda: events.append('login'),
                        upload_object=lambda d: events.append('upload'),
                    )
                self.assertEqual(events, [])
                self.assertFalse(any(cmd[1] == 'copy' for cmd in commands))

        # Security gate false -> blocked before auth.
        raw, lock, query, commands, _, _ = fixture()
        events = []
        with self.assertRaisesRegex(ValueError, 'security'):
            formal_publish.publish(
                raw, lock,
                expected_sha256=sha(raw), build_id='500.1',
                source_repository='goodrain/rainbond', source_commit=COMMIT,
                workflow_run_id='500', workflow_run_attempt=1,
                security_verified=False,
                query=query,
                authenticate_fn=lambda: events.append('login'),
                upload_object=lambda d: events.append('upload'),
            )
        self.assertEqual(events, [])

        # Non-Schema 3 Builder capability label -> blocked before auth.
        raw, lock, query, commands, _, _ = fixture(cap_schema=1)
        events = []
        with self.assertRaisesRegex(ValueError, 'Schema 3'):
            formal_publish.publish(
                raw, lock,
                expected_sha256=sha(raw), build_id='500.1',
                source_repository='goodrain/rainbond', source_commit=COMMIT,
                workflow_run_id='500', workflow_run_attempt=1,
                query=query,
                authenticate_fn=lambda: events.append('login'),
                upload_object=lambda d: events.append('upload'),
            )
        self.assertEqual(events, [])

        # Conflicting standard Run metadata across architectures -> blocked before auth.
        def diverge(arch, meta):
            if arch == 'arm64':
                meta['images'][0]['image'] = 'docker.io/other/ubuntu-noble-run:latest'
        raw, lock, query, commands, _, _ = fixture(edit_builder_meta=diverge)
        events = []
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            formal_publish.publish(
                raw, lock,
                expected_sha256=sha(raw), build_id='500.1',
                source_repository='goodrain/rainbond', source_commit=COMMIT,
                workflow_run_id='500', workflow_run_attempt=1,
                query=query,
                authenticate_fn=lambda: events.append('login'),
                upload_object=lambda d: events.append('upload'),
            )
        self.assertEqual(events, [])

    def test_rejects_incomplete_native_or_sdk_gates_before_auth(self):
        for mode in ('sha', 'build-id', 'smoke', 'buildkit', 'all-version', 'packages', 'run-digest'):
            with self.subTest(mode=mode):
                raw, lock, query, commands, _, _ = fixture()
                manifest = json.loads(raw)
                expected = sha(raw)
                build_id = '500.1'
                if mode == 'sha':
                    expected = '0' * 64
                elif mode == 'build-id':
                    build_id = '500.2'
                elif mode == 'smoke':
                    manifest['smoke_architectures'] = ['amd64']
                elif mode == 'buildkit':
                    manifest['buildkit_smoke']['arm64']['checks']['push'] = False
                elif mode == 'all-version':
                    manifest['all_version_smoke'].pop('arm64')
                elif mode == 'packages':
                    manifest['packages'] = []
                elif mode == 'run-digest':
                    manifest['images']['run'] = manifest['images']['run'].split('@')[0] + '@sha256:' + '0' * 64
                altered = canonical(manifest)
                if mode != 'sha':
                    expected = sha(altered)
                events = []
                with self.assertRaises(ValueError):
                    formal_publish.publish(
                        altered, lock,
                        expected_sha256=expected, build_id=build_id,
                        source_repository='goodrain/rainbond', source_commit=COMMIT,
                        workflow_run_id='500', workflow_run_attempt=1,
                        query=query,
                        authenticate_fn=lambda: events.append('login'),
                        upload_object=lambda d: events.append('upload'),
                    )
                self.assertEqual(events, [])
                self.assertFalse(any(cmd[1] == 'copy' for cmd in commands))

    def test_validate_publication_rejects_schema_violations(self):
        raw, lock, query, _, _, _ = fixture()
        pub, _, _ = self._publish(raw, lock, query)
        self.assertTrue(formal_publish.validate_publication(pub))
        edits = [
            lambda x: x.update(schema_version=2),
            lambda x: x.update(kind='other'),
            lambda x: x['builder'].update(tag='latest'),
            lambda x: x['builder'].update(version='0.0.238-rainbond.1', tag='0.0.238-rainbond.1'),
            lambda x: x['run'].update(tag='0.0.168'),
            lambda x: x['run'].pop('standard_metadata_ref'),
            lambda x: x['evidence'].update(native_verified=False),
            lambda x: x['evidence'].update(security_verified=False),
            lambda x: x['sdk_binding'].update(index_url='https://cdn.example.com/cnb/latest/sdk.json'),
            lambda x: x.update(dependency_mirror='https://cdn.example.com/cnb/releases/0000000000000000/dependencies'),
        ]
        for edit in edits:
            invalid = copy.deepcopy(pub)
            edit(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                formal_publish.validate_publication(invalid)

    def test_cli_plan_publish_and_validate_enforce_safe_files_and_scoped_auth(self):
        raw, lock, query, _, _, _ = fixture()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / 'manifest.json').write_bytes(raw)
            (root / 'lock.json').write_bytes(lock)
            ap = sha(raw).translate(str.maketrans('0123456789abcdef', 'ABCDEFGHIJKLMNOP'))
            plan_out = root / 'planned.json'
            sdk_out = root / 'sdk.json'
            with patch.object(formal_publish, 'command', side_effect=query):
                formal_publish.main([
                    'plan',
                    '--manifest', str(root / 'manifest.json'),
                    '--lock', str(root / 'lock.json'),
                    '--expected-sha256-ap', ap,
                    '--build-id', '500.1',
                    '--source-repository', 'goodrain/rainbond',
                    '--source-commit', COMMIT,
                    '--workflow-run-id', '500',
                    '--workflow-run-attempt', '1',
                    '--output', str(plan_out),
                    '--sdk-binding-output', str(sdk_out),
                ])
            validated = formal_publish.main(['validate', '--file', str(plan_out)])
            self.assertEqual(validated['builder']['version'], '0.0.238')
            self.assertEqual(sha(sdk_out.read_bytes()), validated['sdk_binding']['index_sha256'])

            # Publish CLI calls authenticate with domestic creds only and uploads CAS objects via TOS.
            pub_out = root / 'publication.json'
            uploaded = {}
            def fake_upload_verified(source, destination, tosutil):
                uploaded[destination] = Path(source).read_bytes()
            def fake_open(req, **kwargs):
                for dest, body in uploaded.items():
                    suffix = dest.removeprefix('tos://bucket/cnb')
                    if req.full_url.endswith(suffix):
                        return io.BytesIO(body)
                raise AssertionError('unexpected URL: ' + req.full_url)
            env = {
                'DOMESTIC_DOCKER_USERNAME': 'dom-user',
                'DOMESTIC_DOCKER_PASSWORD': 'dom-pass',
                'DOCKER_USERNAME': 'hub-user',
                'DOCKER_PASSWORD': 'hub-pass',
                'TOS_ACCESS_KEY': 'ak',
                'TOS_SECRET_KEY': 'sk',
                'TOS_ENDPOINT': 'tos-cn-beijing.volces.com',
                'TOS_REGION': 'cn-beijing',
            }
            with patch.dict('os.environ', env, clear=False), \
                    patch.object(formal_publish, 'command', side_effect=query), \
                    patch.object(formal_publish.registry_auth, 'login') as login, \
                    patch.object(formal_publish.release, 'upload_verified', side_effect=fake_upload_verified), \
                    patch.object(formal_publish.inventory, '_safe_open', side_effect=fake_open):
                formal_publish.main([
                    'publish',
                    '--manifest', str(root / 'manifest.json'),
                    '--lock', str(root / 'lock.json'),
                    '--expected-sha256-ap', ap,
                    '--build-id', '500.1',
                    '--source-repository', 'goodrain/rainbond',
                    '--source-commit', COMMIT,
                    '--workflow-run-id', '500',
                    '--workflow-run-attempt', '1',
                    '--tos-prefix', 'tos://bucket/cnb',
                    '--tosutil', '/usr/local/bin/tosutil',
                    '--output', str(pub_out),
                ])
            login.assert_called_once()
            self.assertEqual(login.call_args.args[0], formal_publish.FORMAL_REGISTRY)
            self.assertNotIn('DOCKER_PASSWORD', login.call_args.args[1])
            self.assertNotIn('DOCKER_USERNAME', login.call_args.args[1])
            self.assertEqual(len(uploaded), 3)
            self.assertEqual(json.loads(pub_out.read_bytes()), validated)

    def test_workflow_publish_formal_replaces_publish_latest_after_all_gates(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/prepare-cnb-release.yml').read_text())
        jobs = workflow['jobs']
        self.assertNotIn('publish-latest', jobs)
        self.assertIn('publish-formal', jobs)
        job = jobs['publish-formal']
        self.assertEqual(job['needs'], ['lock', 'assemble', 'smoke-amd64', 'smoke-arm64', 'finalize'])
        self.assertEqual(job['environment'], 'release-v6')
        self.assertIn("github.repository == 'goodrain/rainbond'", job['if'])
        self.assertIn("github.ref == 'refs/heads/main'", job['if'])
        self.assertIn("needs.finalize.result == 'success'", job['if'])
        self.assertFalse(job['concurrency']['cancel-in-progress'])
        self.assertIn('cnb-formal-publish', job['concurrency']['group'])

        step = next(s for s in job['steps'] if 'formal_publish.py publish' in s.get('run', ''))
        self.assertEqual(step['env']['EXPECTED_MANIFEST_SHA256_AP'],
                         '${{ needs.finalize.outputs.formal_manifest_sha256_ap }}')
        self.assertEqual(step['env']['BUILD_ID'], '${{ github.run_id }}.${{ github.run_attempt }}')
        self.assertEqual(step['env']['DOMESTIC_DOCKER_USERNAME'], '${{ secrets.DOMESTIC_DOCKER_USERNAME }}')
        self.assertEqual(step['env']['DOMESTIC_DOCKER_PASSWORD'], '${{ secrets.DOMESTIC_DOCKER_PASSWORD }}')
        self.assertEqual(step['env']['TOS_ACCESS_KEY'], '${{ secrets.CNB_TOS_ACCESS_KEY }}')
        self.assertEqual(step['env']['TOS_SECRET_KEY'], '${{ secrets.CNB_TOS_SECRET_KEY }}')
        self.assertTrue({'DOCKER_USERNAME', 'DOCKER_PASSWORD', 'CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD'}.isdisjoint(step['env']))
        self.assertNotIn(':latest', step['run'])

        upload = next(s for s in job['steps'] if s.get('uses', '').startswith('actions/upload-artifact@'))
        self.assertEqual(upload['with']['name'], 'cnb-formal-publication-${{ github.run_id }}-${{ github.run_attempt }}')
        self.assertIn('publication.json', upload['with']['path'])
        self.assertIn('sdk-binding.json', upload['with']['path'])

        console_pr = next(s for s in jobs['finalize']['steps'] if s.get('id') == 'console-pr')
        self.assertNotIn('console/utils/cnb_build.py', console_pr['with']['add-paths'])

        self.assertIn('publish-formal', jobs['timing-summary']['needs'])
        self.assertNotIn('publish-latest', jobs['timing-summary']['needs'])


if __name__ == '__main__':
    unittest.main()
