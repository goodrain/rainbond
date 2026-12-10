"""Small actual metadata and metadata-only OCI checks for Builder capabilities."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capabilities
from inventory_test import base_root, dep, write_order, write_pack

IDENTITY = {'release': 'v6.13.0-release', 'snapshot': '0123456789abcdef'}
DEFAULTS = {'java': '17', 'nodejs': '24.13.0'}
OCI_IMAGE = 'application/vnd.oci.image.manifest.v1+json'
OCI_CONFIG = 'application/vnd.oci.image.config.v1+json'
DOCKER_IMAGE = 'application/vnd.docker.distribution.manifest.v2+json'
DOCKER_CONFIG = 'application/vnd.docker.container.image.v1+json'


def value(architecture='amd64'):
    return {'schema_version': 1, **IDENTITY, 'architecture': architecture,
            'languages': {'java': [{'version': '17', 'default': True}]}}


def lock_fixture(repair=False):
    result = {**IDENTITY, 'registry': 'registry.example.invalid/rainbond',
              'sources': {'builder': {'repository': 'goodrain/ubuntu-noble-builder', 'commit': '1' * 40}},
              'base': {'build': 'docker.io/paketo/build:0.0.167@sha256:' + 'a' * 64,
                       'run': 'docker.io/paketo/run:0.0.167@sha256:' + 'b' * 64},
              'lifecycle': {'image': 'docker.io/buildpacksio/lifecycle:0.21.30@sha256:' + 'c' * 64},
              'php': {'builder': 'docker.io/paketo/builder-jammy-full:0.3.725@sha256:' + 'd' * 64,
                      'run': 'index.docker.io/paketo/run-jammy-full:latest@sha256:' + 'e' * 64}}
    if repair:
        result['php']['repair'] = {'recipe_version': 'php-jammy-rainbond.3',
                                   'recipe_sha256': 'f' * 64,
                                   'go_image': 'docker.io/library/golang:1.27.4@sha256:' + '9' * 64}
    return result


def provenance(role='builder'):
    return capabilities.image_provenance(lock_fixture(), role)


def paired_run(role='builder'):
    return capabilities.paired_run_reference(lock_fixture(), role, '500.1')


def schema2(architecture='amd64', role='builder'):
    paired = paired_run(role)
    result = {**value(architecture), 'schema_version': 2, 'image_role': role, 'upstream': provenance(role),
              'paired_run': {'kind': 'image', 'reference': paired, 'tag': paired.split('@')[0].rsplit(':', 1)[1],
                             'digest': paired.split('@')[1],
                             'latest': 'registry.cn-hangzhou.aliyuncs.com/goodrain/'
                                       + ('run-jammy-full' if role == 'php_builder' else 'ubuntu-noble-run')
                                       + ':latest@' + paired.split('@')[1]}}
    if role == 'php_builder':
        result['languages'] = {'php': [{'version': '8.3', 'default': True}]}
    return result


def schema3(architecture='amd64', *, languages=None):
    return {'schema_version': 3, 'snapshot': IDENTITY['snapshot'], 'architecture': architecture,
            'languages': copy.deepcopy(languages) if languages is not None else {
                'java': [{'version': '17', 'default': True}],
                'php': [{'version': '8.3', 'default': True}]}}


def image_config(architecture='amd64'):
    return {'architecture': architecture, 'os': 'linux', 'created': '2026-12-10T00:00:00Z',
            'config': {'Labels': {'io.buildpacks.builder.metadata': '{"lifecycle":{}}',
                                  'io.buildpacks.buildpack.order': '[{"group":[]}]',
                                  'existing.label': 'preserved'},
                       'Env': ['CNB_USER_ID=1000'], 'User': '1000:1000',
                       'Entrypoint': ['/cnb/lifecycle/creator'], 'Cmd': ['--help'],
                       'WorkingDir': '/workspace', 'Volumes': {'/layers': {}}},
            'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + 'a' * 64]},
            'history': [{'created_by': 'tiny public fixture'}]}


def blob(layout, document, media_type):
    raw = document if isinstance(document, bytes) else capabilities.canonical(document)
    digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
    (layout / 'blobs/sha256' / digest[7:]).write_bytes(raw)
    return {'mediaType': media_type, 'digest': digest, 'size': len(raw)}


def fixture(layout, architecture='amd64', docker=False):
    (layout / 'blobs/sha256').mkdir(parents=True)
    config = image_config(architecture)
    config_descriptor = blob(layout, config, DOCKER_CONFIG if docker else OCI_CONFIG)
    # The layer is deliberately absent. Labeling/reading metadata must not open it.
    layer = {'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip',
             'digest': 'sha256:' + 'b' * 64, 'size': 104857600}
    manifest = {'schemaVersion': 2, 'mediaType': DOCKER_IMAGE if docker else OCI_IMAGE,
                'config': config_descriptor, 'layers': [layer],
                'annotations': {'preserved.manifest': 'yes'}}
    descriptor = blob(layout, manifest, manifest['mediaType'])
    descriptor.update(platform={'os': 'linux', 'architecture': architecture},
                      annotations={'org.opencontainers.image.ref.name': 'tiny:fixture'})
    index = {'schemaVersion': 2, 'manifests': [descriptor],
             'annotations': {'preserved.index': 'yes'}}
    (layout / 'index.json').write_bytes(capabilities.canonical(index))
    (layout / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
    return config, manifest, index


# capability_id: rainbond.release.cnb-capability-labels
# capability_id: rainbond.release.cnb-image-provenance
class CapabilitiesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_source_builder_records_recipe_commit_actual_build_and_paired_run_without_inventing_an_image(self):
        lock = lock_fixture()
        before = copy.deepcopy(lock)
        result = capabilities.image_provenance(lock, 'builder')
        self.assertEqual(result, {
            'builder': {'kind': 'source', 'repository': 'goodrain/ubuntu-noble-builder', 'commit': '1' * 40,
                        'recipe_path': 'builders/builder/builder.toml',
                        'build_image': {'kind': 'image', 'reference': lock['base']['build'], 'tag': '0.0.167',
                                        'digest': 'sha256:' + 'a' * 64},
                        'lifecycle_image': {'kind': 'image', 'reference': lock['lifecycle']['image'], 'tag': '0.21.30',
                                            'digest': 'sha256:' + 'c' * 64}},
            'run': {'kind': 'image', 'reference': lock['base']['run'], 'tag': '0.0.167',
                    'digest': 'sha256:' + 'b' * 64}})
        self.assertNotIn('reference', result['builder'])
        with self.assertRaises(ValueError):
            capabilities.image_provenance(lock, 'run')
        result['builder']['commit'] = '0' * 40
        self.assertEqual(lock, before)

    def test_php_origin_preserves_latest_or_untagged_pins_and_locked_repair_identity(self):
        lock = lock_fixture(repair=True)
        lock['php']['repair']['unrelated_extra'] = 'excluded from the stable projection'
        result = capabilities.image_provenance(lock, 'php_builder')
        self.assertEqual(result['builder']['kind'], 'derived_image')
        self.assertEqual(result['builder']['source'], {
            'kind': 'image', 'reference': lock['php']['builder'], 'tag': '0.3.725', 'digest': 'sha256:' + 'd' * 64})
        self.assertEqual(result['builder']['repair'], {key: lock['php']['repair'][key]
                                                      for key in ('recipe_version', 'recipe_sha256', 'go_image')})
        self.assertEqual(result['run']['tag'], 'latest')
        self.assertEqual(result['run']['reference'], lock['php']['run'])
        with self.assertRaises(ValueError):
            capabilities.image_provenance(lock, 'php_run')
        del lock['php']['repair']
        lock['php']['builder'] = 'docker.io/paketo/builder-jammy-full@sha256:' + 'd' * 64
        plain = capabilities.image_provenance(lock, 'php_builder')
        self.assertEqual(plain['builder']['kind'], 'image')
        self.assertIsNone(plain['builder']['tag'])
        self.assertEqual(plain['builder']['digest'], 'sha256:' + 'd' * 64)

    def test_malformed_locked_recipe_base_and_image_pins_fail_closed(self):
        edits = [lambda x: x['sources']['builder'].update(commit='not-a-commit'),
                 lambda x: x['sources']['builder'].update(repository='../private/repo'),
                 lambda x: x['sources'].pop('builder'),
                 lambda x: x['base'].pop('build'), lambda x: x['base'].update(run='repo:tag'),
                 lambda x: x['base'].update(build='https://docker.io/paketo/build:tag@sha256:' + 'a' * 64),
                 lambda x: x['lifecycle'].update(image='repo:tag@sha256:bad')]
        for edit in edits:
            lock = lock_fixture()
            edit(lock)
            with self.subTest(lock=lock), self.assertRaises(ValueError):
                capabilities.image_provenance(lock, 'builder')
        for key, invalid in (('recipe_version', ''), ('recipe_sha256', 'bad'), ('go_image', 'golang:latest')):
            lock = lock_fixture(repair=True)
            lock['php']['repair'][key] = invalid
            with self.subTest(key=key), self.assertRaises(ValueError):
                capabilities.image_provenance(lock, 'php_builder')
        with self.assertRaises(ValueError):
            capabilities.image_provenance(lock_fixture(), 'unknown_role')

    def test_image_identity_handles_registry_ports_without_inventing_tags_and_rejects_unsafe_refs(self):
        lock = lock_fixture()
        lock['php']['run'] = 'localhost:5000/team/run@sha256:' + 'b' * 64
        result = capabilities.image_provenance(lock, 'php_builder')
        self.assertIsNone(result['run']['tag'])
        self.assertEqual(result['run']['reference'], lock['php']['run'])
        invalid_names = ('https://registry.example/run:tag', 'repo:tag?query', 'repo:tag#fragment',
                         'registry.example//run:tag', 'registry.example/../run:tag', 'repo:bad tag',
                         'user@registry.example/run:tag', 'localhost:0/run:tag',
                         'localhost:65536/run:tag', 'registry.example/run:', 'repo\\private:tag')
        for reference in invalid_names:
            lock['php']['run'] = reference + '@sha256:' + 'b' * 64
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                capabilities.image_provenance(lock, 'php_builder')

    def test_new_generation_copies_provenance_and_rejects_missing_or_wrong_pair_origins(self):
        root = self.root / 'metadata'
        base_root(root)
        supplied = provenance()
        before = copy.deepcopy(supplied)
        actual = capabilities.generate('amd64', root, IDENTITY, DEFAULTS, schema_version=2, provenance=supplied, paired_run=paired_run())
        self.assertEqual(actual['schema_version'], 2)
        self.assertEqual(actual['release'], IDENTITY['release'])
        self.assertEqual(actual['snapshot'], IDENTITY['snapshot'])
        self.assertNotIn('platform_version', actual)
        self.assertEqual(actual['image_role'], 'builder')
        actual['upstream']['builder']['commit'] = '0' * 40
        self.assertEqual(supplied, before)
        for invalid in (None, {}, provenance('php_builder')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                capabilities.generate('amd64', root, IDENTITY, DEFAULTS, schema_version=2, provenance=invalid, paired_run=paired_run())
        for kind in ('derived_image', 'other'):
            invalid = schema2(role='php_builder')
            invalid['upstream']['builder'] = {'kind': kind, 'source': provenance('php_builder')['builder'],
                                             'repair': {}}
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                capabilities.validate(invalid)

    def test_schema2_requires_builder_role_paired_run_and_consistent_source_identity(self):
        actual = schema2()
        self.assertTrue(capabilities.validate(actual, identity=IDENTITY))
        edits = [lambda x: x.pop('paired_run'), lambda x: x.pop('image_role'), lambda x: x.pop('upstream'),
                 lambda x: x.update(platform_version='v6.13.0-release'), lambda x: x.update(image_role='unknown'),
                 lambda x: x['upstream'].pop('run'), lambda x: x['upstream'].update(extra='unknown'),
                 lambda x: x['upstream']['builder'].update(recipe_path='../builder.toml'),
                 lambda x: x['upstream']['builder'].update(commit='a' * 39),
                 lambda x: x['upstream']['builder'].update(repository='https://example.invalid/repo'),
                 lambda x: x['upstream']['builder'].update(reference='invented image'),
                 lambda x: x['upstream']['builder']['build_image'].update(tag='different'),
                 lambda x: x['upstream']['run'].update(digest='sha256:' + '0' * 64),
                 lambda x: x['upstream']['run'].update(reference='repo:latest'),
                 lambda x: x['upstream']['run'].update(tag=None),
                 lambda x: x['upstream']['builder']['lifecycle_image'].update(kind='source')]
        for edit in edits:
            invalid = copy.deepcopy(actual)
            edit(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                capabilities.validate(invalid)
    def test_run_roles_and_platform_claims_are_rejected_without_a_run_label_writer(self):
        self.assertFalse(hasattr(capabilities, 'run_capabilities'))
        for role in ('run', 'php_run'):
            invalid = schema2()
            invalid['image_role'] = role
            invalid['languages'] = {}
            with self.subTest(role=role), self.assertRaises(ValueError):
                capabilities.validate(invalid)
        invalid = schema2()
        invalid['languages'] = {}
        with self.assertRaises(ValueError):
            capabilities.validate(invalid)
        invalid = schema2(role='php_builder')
        invalid['upstream'] = provenance('builder')
        with self.assertRaises(ValueError):
            capabilities.validate(invalid)
        invalid = schema2(role='php_builder')
        invalid['languages'] = value()['languages']
        with self.assertRaises(ValueError):
            capabilities.validate(invalid)

    def test_paired_run_reference_reuses_unmodified_upstream_digest_and_candidate_producer_identity(self):
        lock = lock_fixture()
        for role, repository, origin in (('builder', 'ubuntu-noble-run', lock['base']['run']),
                                          ('php_builder', 'run-jammy-full', lock['php']['run'])):
            expected = lock['registry'] + '/' + repository + ':6.13.0-cnb.' + lock['snapshot'] + '.500.1@' + origin.split('@')[1]
            self.assertEqual(capabilities.paired_run_reference(lock, role, '500.1'), expected)
            value = schema2(role=role)
            self.assertEqual(value['paired_run']['reference'], expected)
            self.assertEqual(value['paired_run']['digest'], value['upstream']['run']['digest'])
            self.assertNotEqual(value['paired_run']['reference'], value['upstream']['run']['reference'])
        for role in ('run', 'php_run', 'unknown'):
            with self.subTest(role=role), self.assertRaises(ValueError):
                capabilities.paired_run_reference(lock, role, '500.1')
        for build_id in ('', 'unsafe/input', 'a' * 41):
            with self.subTest(build_id=build_id), self.assertRaises(ValueError):
                capabilities.paired_run_reference(lock, 'builder', build_id)
        for field, invalid in (('registry', '../wrong'), ('snapshot', 'bad'), ('release', 'wrong')):
            changed = {**lock, field: invalid}
            with self.subTest(field=field), self.assertRaises(ValueError):
                capabilities.paired_run_reference(changed, 'builder', '500.1')

    def test_paired_run_distribution_keeps_source_identity_and_points_to_the_actual_daily_run_destination(self):
        self.assertEqual(capabilities.DAILY_REGISTRY, 'registry.cn-hangzhou.aliyuncs.com/goodrain')
        self.assertEqual(capabilities.DAILY_REPOSITORIES, {
            'builder': 'ubuntu-noble-builder', 'run': 'ubuntu-noble-run',
            'php_builder': 'builder-jammy-full', 'php_run': 'run-jammy-full'})
        for role, run_repo in (('builder', 'ubuntu-noble-run'), ('php_builder', 'run-jammy-full')):
            source = paired_run(role)
            actual = capabilities.paired_run_identity(role, source)
            self.assertEqual(actual, schema2(role=role)['paired_run'])
            self.assertEqual(actual['reference'], source)
            self.assertEqual(actual['latest'], 'registry.cn-hangzhou.aliyuncs.com/goodrain/' + run_repo
                             + ':latest@' + actual['digest'])
            self.assertIn('.500.1@', actual['reference'])
            self.assertNotIn('6.13.0', actual['latest'])
            value = schema2(role=role)
            self.assertEqual(value['release'], IDENTITY['release'])
            self.assertEqual(value['snapshot'], IDENTITY['snapshot'])
            self.assertNotIn('platform_version', value)
        for invalid_role in ('run', 'php_run', 'unknown'):
            with self.subTest(role=invalid_role), self.assertRaises(ValueError):
                capabilities.paired_run_identity(invalid_role, paired_run())

    def test_wrong_daily_run_namespace_repository_tag_or_digest_is_rejected(self):
        expected = schema2()['paired_run']['latest']
        invalid_destinations = (None, 'invalid', expected.replace('/goodrain/', '/other/'),
                                expected.replace('registry.cn-hangzhou.aliyuncs.com', 'registry.example.invalid'),
                                expected.replace('ubuntu-noble-run', 'run-jammy-full'),
                                expected.replace(':latest@', ':v6.13.0-release@'),
                                expected.replace('sha256:' + 'b' * 64, 'sha256:' + '0' * 64))
        for destination in invalid_destinations:
            invalid = schema2()
            invalid['paired_run']['latest'] = destination
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                capabilities.validate(invalid)
        invalid = schema2()
        del invalid['paired_run']['latest']
        with self.assertRaises(ValueError):
            capabilities.validate(invalid)
        invalid = schema2()
        invalid['paired_run']['unexpected'] = 'excluded'
        with self.assertRaises(ValueError):
            capabilities.validate(invalid)

    def test_changed_or_mispaired_run_digest_tag_and_snapshot_are_rejected(self):
        edits = [lambda x: x['paired_run'].update(digest='sha256:' + '0' * 64),
                 lambda x: x['paired_run'].update(reference=x['paired_run']['reference'].replace('sha256:' + 'b' * 64, 'sha256:' + '0' * 64), digest='sha256:' + '0' * 64),
                 lambda x: x['paired_run'].update(tag='v6.13.0-release'),
                 lambda x: x['paired_run'].update(reference=x['paired_run']['reference'].replace('ubuntu-noble-run', 'run-jammy-full')),
                 lambda x: x.update(snapshot='f' * 16), lambda x: x.update(release='v6.12.0-release')]
        for edit in edits:
            invalid = schema2()
            edit(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                capabilities.validate(invalid)
        root = self.root / 'metadata'
        base_root(root)
        with self.assertRaises(ValueError):
            capabilities.generate('amd64', root, IDENTITY, DEFAULTS, schema_version=2, provenance=provenance())
        with self.assertRaises(ValueError):
            capabilities.generate('amd64', root, IDENTITY, DEFAULTS, schema_version=2, provenance=provenance(), paired_run='upstream:latest')

    def test_old_schema1_schema2_and_new_schema3_labels_all_round_trip_through_config_and_layout(self):
        for number, actual in enumerate((value(), schema2(), schema2(role='php_builder'), schema3())):
            with self.subTest(number=number):
                config = capabilities.label_config(image_config(), actual)
                self.assertEqual(capabilities.read_config(config, identity=IDENTITY), actual)
                layout = self.root / str(number)
                fixture(layout)
                digest = capabilities.label_layout(layout, actual)
                index = json.loads((layout / 'index.json').read_bytes())
                self.assertEqual(index['manifests'][0]['digest'], digest)

    def test_schema3_is_default_and_allows_shared_noble_php_coexistence(self):
        root = self.root / 'shared-noble'
        base_root(root)
        write_pack(root, 'paketo-buildpacks/php-dist', '3.1.0', [
            dep('php', '8.3.12', stack='io.buildpacks.stacks.noble'),
            dep('php', '8.4.2', stack='io.buildpacks.stacks.noble')])
        write_pack(root, 'paketo-buildpacks/php', '1.0.0',
                   children=[('paketo-buildpacks/php-dist', '3.1.0')])
        order_file = root / 'cnb/order.toml'
        order_file.write_text(
            order_file.read_text()
            + '\n[[order]]\n[[order.group]]\nid = "paketo-buildpacks/php"\nversion = "1.0.0"\n'
        )
        actual = capabilities.generate('amd64', root, {'snapshot': IDENTITY['snapshot']},
                                       {**DEFAULTS, 'php': '8.3'})
        self.assertEqual(set(actual), {'schema_version', 'snapshot', 'architecture', 'languages'})
        self.assertEqual(actual, {
            'schema_version': 3,
            'snapshot': IDENTITY['snapshot'],
            'architecture': 'amd64',
            'languages': {
                'java': [{'version': '17', 'default': True}],
                'nodejs': [{'version': '22.22.0', 'default': False},
                           {'version': '24.13.0', 'default': True}],
                'php': [{'version': '8.3', 'default': True},
                        {'version': '8.4', 'default': False}],
            },
        })
        self.assertTrue(capabilities.validate(actual, identity={'snapshot': IDENTITY['snapshot']}, architecture='amd64'))
        self.assertTrue(capabilities.validate(actual, identity=IDENTITY, architecture='amd64'))
        for forbidden_key, forbidden_val in (('release', 'v6.13.0-release'), ('image_role', 'builder'),
                                             ('upstream', provenance()), ('paired_run', schema2()['paired_run']),
                                             ('platform_version', 'v6.13.0-release')):
            invalid = copy.deepcopy(actual)
            invalid[forbidden_key] = forbidden_val
            with self.subTest(forbidden_key=forbidden_key), self.assertRaises(ValueError):
                capabilities.validate(invalid)
        with self.assertRaises(ValueError):
            capabilities.generate('amd64', root, IDENTITY, {**DEFAULTS, 'php': '8.3'},
                                  provenance=provenance(), paired_run=paired_run())
        with self.assertRaises(ValueError):
            capabilities.validate(actual, identity={'snapshot': 'f' * 16})
        # Schema 1 & 2 continue to enforce strict PHP separation.
        for legacy in (value(), schema2()):
            legacy['languages']['php'] = [{'version': '8.3', 'default': True}]
            with self.assertRaises(ValueError):
                capabilities.validate(legacy)

    def test_finished_metadata_generates_deterministic_sdk_versions_and_policy_defaults(self):
        root = self.root / 'metadata'
        base_root(root)
        first = capabilities.generate('amd64', root, IDENTITY, DEFAULTS)
        second = capabilities.generate('amd64', root, dict(reversed(list(IDENTITY.items()))),
                                       dict(reversed(list(DEFAULTS.items()))))
        self.assertEqual(capabilities.canonical(first), capabilities.canonical(second))
        self.assertEqual(first, {
            'schema_version': 3,
            'snapshot': IDENTITY['snapshot'],
            'architecture': 'amd64',
            'languages': {
                'java': [{'version': '17', 'default': True}],
                'nodejs': [{'version': '22.22.0', 'default': False},
                           {'version': '24.13.0', 'default': True}]}})
        self.assertNotIn('11.10.6', capabilities.canonical(first).decode())
        self.assertNotIn('8', [row['version'] for row in first['languages']['java']])
        legacy_v2 = capabilities.generate('amd64', root, IDENTITY, DEFAULTS, schema_version=2, provenance=provenance(), paired_run=paired_run())
        self.assertEqual(legacy_v2, {**schema2(), 'languages': first['languages']})

    def test_architecture_specific_versions_do_not_inherit_the_global_intersection(self):
        root = self.root / 'metadata'
        write_pack(root, 'paketo-buildpacks/node-engine', '8.13.0', [
            dep('node', '24.13.0', arch='amd64'), dep('node', '26.0.0', arch='amd64'),
            dep('node', '24.13.0', arch='arm64')])
        write_pack(root, 'paketo-buildpacks/nodejs', '10.0.0',
                   children=[('paketo-buildpacks/node-engine', '8.13.0')])
        write_order(root, [('paketo-buildpacks/nodejs', '10.0.0')])
        x64 = capabilities.generate('amd64', root, IDENTITY, {'nodejs': '24.13.0'})
        arm = capabilities.generate('arm64', root, IDENTITY, {'nodejs': '24.13.0'})
        self.assertEqual([row['version'] for row in x64['languages']['nodejs']], ['24.13.0', '26.0.0'])
        self.assertEqual(arm['languages']['nodejs'], [{'version': '24.13.0', 'default': True}])
        self.assertEqual(arm['architecture'], 'arm64')

    def test_php_capabilities_follow_only_the_actual_jammy_builder_root(self):
        root = self.root / 'php'
        write_pack(root, 'paketo-buildpacks/php-dist', '3.1.0', [
            dep('php', '8.3.12', stack='io.buildpacks.stacks.jammy'),
            dep('php', '8.4.1', stack='io.buildpacks.stacks.noble'),
            dep('php', '8.5.0', arch='arm64', stack='io.buildpacks.stacks.jammy')])
        write_pack(root, 'paketo-buildpacks/php', '1.0.0',
                   children=[('paketo-buildpacks/php-dist', '3.1.0')])
        write_order(root, [('paketo-buildpacks/php', '1.0.0')])
        actual = capabilities.generate('amd64-php', root, IDENTITY, {'php': '8.3'})
        self.assertEqual(actual['schema_version'], 3)
        self.assertEqual(actual['languages'], {'php': [{'version': '8.3', 'default': True}]})
        with self.assertRaises(ValueError):
            capabilities.generate('arm64-php', root, IDENTITY, {'php': '8.3'})

    def test_missing_order_and_missing_or_unavailable_defaults_fail_closed(self):
        root = self.root / 'metadata'
        base_root(root)
        for defaults in ({}, {'java': '21', 'nodejs': '24.13.0'}, {'java': '17'}):
            with self.subTest(defaults=defaults), self.assertRaises(ValueError):
                capabilities.generate('amd64', root, IDENTITY, defaults)
        (root / 'cnb/order.toml').unlink()
        with self.assertRaisesRegex(ValueError, 'order'):
            capabilities.generate('amd64', root, IDENTITY, DEFAULTS)

    def test_empty_or_auxiliary_metadata_cannot_define_capabilities(self):
        root = self.root / 'metadata'
        root.mkdir()
        with self.assertRaises(ValueError):
            capabilities.generate('amd64', root, IDENTITY, DEFAULTS)
        write_pack(root, 'paketo-buildpacks/node-engine', '8.13.0', [dep('node', '24.13.0')])
        write_order(root, [('paketo-buildpacks/node-engine', '8.13.0')])
        with self.assertRaises(ValueError):
            capabilities.generate('amd64', root, IDENTITY, {'nodejs': '24.13.0'})

    def test_schema_rejects_invalid_identity_versions_defaults_and_architecture(self):
        edits = [lambda x: x.update(schema_version=True), lambda x: x.update(schema_version=2),
                 lambda x: x.update(snapshot='not-a-snapshot'), lambda x: x.update(release=''),
                 lambda x: x.update(architecture='x86_64'), lambda x: x.update(images={'builder': 'stale'}),
                 lambda x: x.update(languages={}), lambda x: x['languages'].update(unknown=[]),
                 lambda x: x['languages']['java'].append({'version': '17', 'default': False}),
                 lambda x: x['languages']['java'][0].update(version='17.0'),
                 lambda x: x['languages']['java'][0].update(default=False),
                 lambda x: x['languages']['java'][0].update(default=1),
                 lambda x: x['languages']['java'][0].update(extra='unsafe')]
        for edit in edits:
            invalid = value()
            edit(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                capabilities.validate(invalid)
        self.assertTrue(capabilities.validate(value(), identity=IDENTITY, architecture='amd64'))
        with self.assertRaises(ValueError):
            capabilities.validate(value(), identity={**IDENTITY, 'snapshot': 'f' * 16})
        with self.assertRaises(ValueError):
            capabilities.validate(value(), architecture='arm64')

    def test_config_only_read_round_trip_preserves_every_other_label_and_runtime_field(self):
        original = image_config()
        actual = capabilities.label_config(original, value())
        self.assertEqual(capabilities.read_config(actual, identity=IDENTITY, architecture='amd64'), value())
        self.assertEqual(original, image_config())
        self.assertEqual(actual['config']['Labels'][capabilities.LABEL], capabilities.canonical(value()).decode())
        del actual['config']['Labels'][capabilities.LABEL]
        self.assertEqual(actual, original)
        with self.assertRaises(ValueError):
            capabilities.label_config(image_config('arm64'), value())

    def test_missing_illegal_duplicate_or_platform_mismatched_config_labels_are_rejected(self):
        labels = [None, '', '{broken', '[]', 'null', json.dumps({**value(), 'architecture': 'arm64'}),
                  '{"schema_version":1,"schema_version":1}', json.dumps(value()) + ' extra']
        for label in labels:
            config = image_config()
            if label is not None:
                config['config']['Labels'][capabilities.LABEL] = label
            with self.subTest(label=label), self.assertRaises(ValueError):
                capabilities.read_config(config)
        for invalid in (None, [], {}, {'config': []}, {'os': 'windows', 'architecture': 'amd64', 'config': {}}):
            with self.subTest(config=invalid), self.assertRaises(ValueError):
                capabilities.label_config(invalid, value())

    def test_oci_and_docker_layout_final_digest_is_bound_to_the_labeled_config_without_layer_reads(self):
        for docker in (False, True):
            with self.subTest(docker=docker):
                layout = self.root / str(docker)
                old_config, old_manifest, old_index = fixture(layout, docker=docker)
                original_read = Path.read_bytes
                opened = []
                def read(path):
                    opened.append(path.name)
                    if path.name == 'b' * 64:
                        self.fail('filesystem layer was opened')
                    return original_read(path)
                with patch.object(Path, 'read_bytes', read):
                    final_digest = capabilities.label_layout(layout, value())
                index = json.loads((layout / 'index.json').read_bytes())
                descriptor = index['manifests'][0]
                manifest_raw = (layout / 'blobs/sha256' / final_digest[7:]).read_bytes()
                manifest = json.loads(manifest_raw)
                config_descriptor = manifest['config']
                config_raw = (layout / 'blobs/sha256' / config_descriptor['digest'][7:]).read_bytes()
                config = json.loads(config_raw)
                self.assertEqual(final_digest, descriptor['digest'])
                self.assertNotEqual(final_digest, old_index['manifests'][0]['digest'])
                self.assertEqual(final_digest, 'sha256:' + hashlib.sha256(manifest_raw).hexdigest())
                self.assertEqual(descriptor['size'], len(manifest_raw))
                self.assertEqual(config_descriptor['digest'], 'sha256:' + hashlib.sha256(config_raw).hexdigest())
                self.assertEqual(config_descriptor['size'], len(config_raw))
                self.assertEqual(capabilities.read_config(config), value())
                self.assertNotIn(final_digest, config['config']['Labels'][capabilities.LABEL])
                self.assertEqual(manifest['layers'], old_manifest['layers'])
                self.assertEqual(manifest['annotations'], old_manifest['annotations'])
                del config['config']['Labels'][capabilities.LABEL]
                self.assertEqual(config, old_config)
                comparable = copy.deepcopy(index)
                comparable['manifests'][0].update(digest=old_index['manifests'][0]['digest'],
                                                  size=old_index['manifests'][0]['size'])
                self.assertEqual(comparable, old_index)
                self.assertNotIn('b' * 64, opened)
                self.assertEqual(capabilities.label_layout(layout, value()), final_digest)

    def test_metadata_read_failures_and_atomic_root_failure_do_not_publish_a_partial_graph(self):
        layout = self.root / 'missing'
        fixture(layout)
        before = (layout / 'index.json').read_bytes()
        (layout / 'oci-layout').unlink()
        with self.assertRaises(ValueError):
            capabilities.label_layout(layout, value())
        self.assertEqual((layout / 'index.json').read_bytes(), before)
        layout = self.root / 'replace-failure'
        fixture(layout)
        before = (layout / 'index.json').read_bytes()
        with patch.object(capabilities.os, 'replace', side_effect=OSError('controlled write failure')):
            with self.assertRaises(OSError):
                capabilities.label_layout(layout, value())
        self.assertEqual((layout / 'index.json').read_bytes(), before)
        self.assertEqual(list(layout.glob('.capabilities-*')), [])

    def test_layout_rejects_corrupt_digest_size_platform_and_index_before_writing(self):
        for mode in ('manifest-digest', 'manifest-size', 'config-digest', 'config-size',
                     'platform', 'wrong-architecture', 'index', 'media-type', 'config-link'):
            with self.subTest(mode=mode):
                layout = self.root / mode
                config, manifest, index = fixture(layout)
                if mode == 'manifest-digest':
                    (layout / 'blobs/sha256' / index['manifests'][0]['digest'][7:]).write_text('{}')
                elif mode == 'manifest-size':
                    index['manifests'][0]['size'] += 1
                elif mode == 'config-digest':
                    (layout / 'blobs/sha256' / manifest['config']['digest'][7:]).write_text('{}')
                elif mode == 'config-size':
                    manifest['config']['size'] += 1
                    updated = blob(layout, manifest, OCI_IMAGE)
                    index['manifests'][0].update(updated)
                elif mode == 'platform':
                    index['manifests'][0]['platform']['architecture'] = 'arm64'
                elif mode == 'wrong-architecture':
                    config['architecture'] = 'arm64'
                    manifest['config'] = blob(layout, config, OCI_CONFIG)
                    index['manifests'][0].update(blob(layout, manifest, OCI_IMAGE))
                elif mode == 'index':
                    index['manifests'].append(copy.deepcopy(index['manifests'][0]))
                elif mode == 'media-type':
                    index['manifests'][0]['mediaType'] = 'application/vnd.oci.image.index.v1+json'
                elif mode == 'config-link':
                    path = layout / 'blobs/sha256' / manifest['config']['digest'][7:]
                    target = self.root / 'outside-config'
                    target.write_bytes(path.read_bytes())
                    path.unlink()
                    path.symlink_to(target)
                (layout / 'index.json').write_bytes(capabilities.canonical(index))
                before = (layout / 'index.json').read_bytes()
                with self.assertRaises(ValueError):
                    capabilities.label_layout(layout, value())
                self.assertEqual((layout / 'index.json').read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
