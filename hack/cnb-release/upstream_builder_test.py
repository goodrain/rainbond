"""Capture official Builder edition facts using bounded synthetic metadata only."""
import base64
import copy
import hashlib
import json
import unittest

import upstream_builder as upstream

REPOSITORY = 'paketo-buildpacks/ubuntu-noble-builder'
IMAGE_REPOSITORY = 'docker.io/paketobuildpacks/ubuntu-noble-builder'
COMMIT = 'a' * 40
RECIPE_PATH = 'builders/builder/builder.toml'
RECIPE = b'''# Original upstream release recipe, kept intact.\n[build]\nimage = "docker.io/paketobuildpacks/ubuntu-noble-build:0.0.167"\n[run]\n[[run.images]]\nimage = "docker.io/paketobuildpacks/ubuntu-noble-run:latest"\n[stack]\nid = "io.buildpacks.stacks.noble"\n[lifecycle]\nversion = "0.21.30"\n[[buildpacks]]\nuri = "docker://docker.io/paketobuildpacks/php:3.8.4"\nversion = "3.8.4"\n[[order]]\n[[order.group]]\nid = "paketo-buildpacks/php"\nversion = "3.8.4"\n'''


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


def blob_sha(raw):
    return hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()


class Fixture:
    def __init__(self, *, tags=None, edit_config=None, recipe=RECIPE):
        self.tags = tags or ['latest', '0.0.9', '0.0.10', '0.0.11-rc.1', '0.0.10-arm64', 'internal-99.0.0']
        self.recipe = recipe
        self.commands = []
        self.requests = []
        self.objects = {}
        self.children = {}
        rows = []
        for arch in ('amd64', 'arm64'):
            metadata = {'stack': {'runImage': {'image': 'docker.io/paketobuildpacks/ubuntu-noble-run:latest', 'mirrors': None}},
                        'lifecycle': {'version': '0.21.30'}}
            config = {'os': 'linux', 'architecture': arch,
                      'config': {'Labels': {'io.buildpacks.builder.metadata': canonical(metadata).decode(),
                                            'org.opencontainers.image.version': '24.04'}}}
            if edit_config:
                edit_config(arch, config)
            config_raw = canonical(config)
            self.objects[digest(config_raw)] = config_raw
            child = canonical({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                               'config': {'mediaType': 'application/vnd.oci.image.config.v1+json',
                                          'digest': digest(config_raw), 'size': len(config_raw)},
                               'layers': [{'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip',
                                           'digest': 'sha256:' + 'f' * 64, 'size': 999999999}]})
            self.objects[digest(child)] = child
            self.children[arch] = digest(child)
            rows.append({'mediaType': 'application/vnd.oci.image.manifest.v1+json', 'digest': digest(child),
                         'size': len(child), 'platform': {'os': 'linux', 'architecture': arch}})
        root = canonical({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json', 'manifests': rows})
        self.root_digest = digest(root)
        self.objects[self.root_digest] = root
        self.release = {'tag_name': 'v0.0.10', 'draft': False, 'prerelease': False,
                        'target_commitish': 'main', 'html_url': 'https://github.com/' + REPOSITORY + '/releases/tag/v0.0.10'}
        self.tag_commit = COMMIT

    def query(self, command):
        self.commands.append(list(command))
        if command == ['crane', 'ls', IMAGE_REPOSITORY]:
            return '\n'.join(self.tags)
        if command[:2] == ['crane', 'digest']:
            return self.root_digest
        if command[:2] in (['crane', 'manifest'], ['crane', 'blob']):
            return self.objects[command[-1].rsplit('@', 1)[1]]
        raise AssertionError('filesystem layers or unexpected external command: ' + str(command))

    def request(self, url):
        self.requests.append(url)
        prefix = 'https://api.github.com/repos/' + REPOSITORY
        if url == prefix + '/releases/tags/0.0.10':
            return None
        if url == prefix + '/releases/tags/v0.0.10':
            return copy.deepcopy(self.release)
        if url == prefix + '/git/ref/tags/v0.0.10':
            return {'object': {'type': 'commit', 'sha': self.tag_commit}}
        if url == prefix + '/contents/' + RECIPE_PATH + '?ref=' + COMMIT:
            return {'type': 'file', 'path': RECIPE_PATH, 'encoding': 'base64',
                    'content': base64.b64encode(self.recipe).decode(), 'sha': blob_sha(self.recipe)}
        raise AssertionError('source was not read by the exact release commit: ' + url)

    def capture(self, **kwargs):
        return upstream.capture(REPOSITORY, IMAGE_REPOSITORY, query=self.query, request=self.request, **kwargs)


# capability_id: rainbond.release.cnb-upstream-release-lock
class UpstreamBuilderTests(unittest.TestCase):
    def test_numeric_stable_selection_excludes_mutable_prerelease_and_arch_aliases(self):
        value = Fixture().capture()
        self.assertEqual(value['version'], '0.0.10')
        self.assertEqual(value['tag'], '0.0.10')
        self.assertTrue(value['image'].startswith(IMAGE_REPOSITORY + ':0.0.10@sha256:'))
        self.assertEqual(value['release']['tag'], 'v0.0.10')
        self.assertEqual(value['release']['commit'], COMMIT)
        v_only = Fixture(tags=['latest', 'v0.0.10', 'v0.0.9', 'v0.0.10-amd64']).capture()
        self.assertEqual(v_only['version'], '0.0.10')
        self.assertEqual(v_only['tag'], 'v0.0.10')
        with self.assertRaises(ValueError):
            Fixture(tags=['latest', 'internal', 'v1.0.0-rc.1', '1.0.0-arm64']).capture()

    def test_recipe_identity_is_exact_and_floating_run_is_not_invented_from_build_or_os(self):
        fixture = Fixture()
        value = fixture.capture()
        recipe = value['recipe']
        self.assertEqual((recipe['repository'], recipe['commit'], recipe['path']), (REPOSITORY, COMMIT, RECIPE_PATH))
        self.assertEqual(recipe['source_sha256'], hashlib.sha256(RECIPE).hexdigest())
        self.assertEqual(recipe['canonical_sha256'], hashlib.sha256(canonical(recipe['document'])).hexdigest())
        self.assertEqual(recipe['document']['build']['image'], 'docker.io/paketobuildpacks/ubuntu-noble-build:0.0.167')
        self.assertEqual(recipe['document']['buildpacks'][0]['version'], '3.8.4')
        self.assertEqual(recipe['document']['order'][0]['group'][0]['version'], '3.8.4')
        self.assertEqual(recipe['document']['lifecycle']['version'], '0.21.30')
        self.assertEqual(value['architectures'], ['amd64', 'arm64'])
        declaration = value['native_run']['declarations'][0]
        self.assertEqual(declaration['kind'], 'floating')
        self.assertEqual(declaration['tag'], 'latest')
        self.assertIsNone(declaration['version'])
        self.assertIsNone(declaration['digest'])
        self.assertEqual(set(value['native_run']['by_architecture']), {'amd64', 'arm64'})
        self.assertFalse(any(command[1] in ('pull', 'export', 'mutate', 'copy', 'push') for command in fixture.commands))
        blob_reads = [command[-1].rsplit('@', 1)[1] for command in fixture.commands if command[1] == 'blob']
        self.assertNotIn('sha256:' + 'f' * 64, blob_reads)

    def test_versioned_and_digest_run_facts_are_distinct_from_floating_tags(self):
        def edit(arch, config):
            metadata = {'images': [{'image': 'docker.io/paketobuildpacks/ubuntu-noble-run:v0.0.167'}],
                        'lifecycle': {'version': '0.21.30'}}
            config['config']['Labels']['io.buildpacks.builder.metadata'] = canonical(metadata).decode()
        recipe = RECIPE.replace(b'ubuntu-noble-run:latest', b'ubuntu-noble-run:v0.0.167')
        value = Fixture(edit_config=edit, recipe=recipe).capture()
        run = value['native_run']['declarations'][0]
        self.assertEqual((run['kind'], run['tag'], run['version']), ('versioned', 'v0.0.167', '0.0.167'))
        self.assertEqual(value['native_run']['by_architecture']['amd64']['source'], 'images')
        self.assertEqual(upstream.reference_facts('docker.io/example/run@sha256:' + 'b' * 64)['kind'], 'digest')
        self.assertEqual(upstream.reference_facts('docker.io/example/run:stable')['kind'], 'tagged')

    def test_only_the_matching_formal_github_release_is_accepted(self):
        for field, replacement in [('draft', True), ('prerelease', True), ('tag_name', 'v0.0.11'), ('draft', None)]:
            fixture = Fixture(); fixture.release[field] = replacement
            with self.subTest(field=field, replacement=replacement), self.assertRaises(ValueError):
                fixture.capture()

    def test_source_and_registry_tags_cannot_move_during_capture(self):
        fixture = Fixture(); reads = 0; original_request = fixture.request
        def moving_source(url):
            nonlocal reads
            if '/git/ref/tags/' in url:
                reads += 1
                return {'object': {'type': 'commit', 'sha': COMMIT if reads == 1 else 'b' * 40}}
            return original_request(url)
        with self.assertRaises(ValueError):
            upstream.capture(REPOSITORY, IMAGE_REPOSITORY, query=fixture.query, request=moving_source)
        fixture = Fixture(); reads = 0; original_query = fixture.query
        def moving_registry(command):
            nonlocal reads
            if command[:2] == ['crane', 'digest']:
                reads += 1
                return fixture.root_digest if reads == 1 else 'sha256:' + 'e' * 64
            return original_query(command)
        with self.assertRaises(ValueError):
            upstream.capture(REPOSITORY, IMAGE_REPOSITORY, query=moving_registry, request=fixture.request)

    def test_exact_commit_source_reader_and_git_blob_integrity_are_required(self):
        for field, replacement in [('repository', 'other/recipe'), ('commit', 'b' * 40), ('path', 'other.toml')]:
            fixture = Fixture()
            def reader(repository, commit, path):
                value = {'repository': repository, 'commit': commit, 'path': path, 'content': RECIPE}
                value[field] = replacement
                return value
            with self.subTest(field=field), self.assertRaises(ValueError):
                fixture.capture(source_reader=reader)
        fixture = Fixture(); original_request = fixture.request
        def changed_blob(url):
            value = original_request(url)
            if '/contents/' in url:
                value['sha'] = 'b' * 40
            return value
        with self.assertRaises(ValueError):
            upstream.capture(REPOSITORY, IMAGE_REPOSITORY, query=fixture.query, request=changed_blob)

    def test_run_declarations_and_lifecycle_must_match_both_architectures_and_recipe(self):
        for mode in ('different-arch', 'recipe-run', 'lifecycle'):
            def edit(arch, config):
                m = json.loads(config['config']['Labels']['io.buildpacks.builder.metadata'])
                if mode == 'different-arch' and arch == 'arm64':
                    m['stack']['runImage']['image'] = 'docker.io/other/run:latest'
                if mode == 'lifecycle':
                    m['lifecycle']['version'] = '0.21.31'
                config['config']['Labels']['io.buildpacks.builder.metadata'] = canonical(m).decode()
            recipe = RECIPE.replace(b'ubuntu-noble-run:latest', b'other-run:latest') if mode == 'recipe-run' else RECIPE
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                Fixture(edit_config=edit, recipe=recipe).capture()

    def test_missing_illegal_or_wrong_architecture_native_metadata_is_rejected(self):
        for mode in ('missing', 'json', 'run-list', 'reference', 'nonstandard-key', 'architecture'):
            def edit(arch, config):
                if arch != 'arm64': return
                if mode == 'missing': config['config']['Labels'].pop('io.buildpacks.builder.metadata')
                elif mode == 'json': config['config']['Labels']['io.buildpacks.builder.metadata'] = '{'
                elif mode == 'architecture': config['architecture'] = 'amd64'
                else:
                    m = {'lifecycle': {'version': '0.21.30'}}
                    if mode == 'nonstandard-key':
                        m['runImages'] = [{'image': 'docker.io/paketobuildpacks/ubuntu-noble-run:latest'}]
                    else:
                        m['images'] = 'bad' if mode == 'run-list' else [{'image': 'https://example.invalid/run'}]
                    config['config']['Labels']['io.buildpacks.builder.metadata'] = canonical(m).decode()
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                Fixture(edit_config=edit).capture()

    def test_alias_tags_for_one_version_must_resolve_to_identical_image_bytes(self):
        fixture = Fixture(tags=['0.0.10', 'v0.0.10']); original_query = fixture.query
        def different_alias(command):
            if command[:2] == ['crane', 'digest'] and command[-1].endswith(':v0.0.10'):
                return 'sha256:' + 'e' * 64
            return original_query(command)
        with self.assertRaises(ValueError):
            upstream.capture(REPOSITORY, IMAGE_REPOSITORY, query=different_alias, request=fixture.request)

    def test_annotated_tag_resolves_to_real_commit_and_cycles_are_rejected(self):
        fixture = Fixture(); original_request = fixture.request
        def annotated(url):
            if '/git/ref/tags/' in url:
                return {'object': {'type': 'tag', 'sha': 'b' * 40}}
            if '/git/tags/' in url:
                return {'object': {'type': 'commit', 'sha': COMMIT}}
            return original_request(url)
        value = upstream.capture(REPOSITORY, IMAGE_REPOSITORY, query=fixture.query, request=annotated)
        self.assertEqual(value['release']['commit'], COMMIT)
        def cyclic(url):
            if '/git/ref/tags/' in url or '/git/tags/' in url:
                return {'object': {'type': 'tag', 'sha': 'b' * 40}}
            return original_request(url)
        with self.assertRaises(ValueError):
            upstream.capture(REPOSITORY, IMAGE_REPOSITORY, query=fixture.query, request=cyclic)

    def test_invalid_capture_inputs_fail_with_validation_errors(self):
        for repository, image, arches in [(None, IMAGE_REPOSITORY, ['amd64']),
                                          (REPOSITORY, None, ['amd64']),
                                          (REPOSITORY, IMAGE_REPOSITORY, ['amd64', {}]),
                                          (REPOSITORY, IMAGE_REPOSITORY + ':latest', ['amd64']),
                                          (REPOSITORY, IMAGE_REPOSITORY, ['amd64', 'amd64'])]:
            fixture = Fixture()
            with self.subTest(repository=repository, image=image, arches=arches), self.assertRaises(ValueError):
                upstream.capture(repository, image, architectures=arches, query=fixture.query, request=fixture.request)

    def test_missing_release_and_corrupt_original_image_bytes_do_not_create_a_lock(self):
        fixture = Fixture()
        def absent_release(url):
            if '/releases/tags/' in url: return None
            return fixture.request(url)
        with self.assertRaises(ValueError):
            upstream.capture(REPOSITORY, IMAGE_REPOSITORY, query=fixture.query, request=absent_release)
        for mode in ('root', 'child', 'config'):
            fixture = Fixture()
            if mode == 'root': checksum = fixture.root_digest
            elif mode == 'child': checksum = fixture.children['amd64']
            else: checksum = json.loads(fixture.objects[fixture.children['amd64']])['config']['digest']
            fixture.objects[checksum] += b'\n'
            with self.subTest(mode=mode), self.assertRaises(ValueError): fixture.capture()

    def test_conflicting_modern_and_legacy_run_metadata_is_rejected(self):
        def edit_conflict(arch, config):
            value = json.loads(config['config']['Labels']['io.buildpacks.builder.metadata'])
            value['images'] = [{'image': 'docker.io/other/run:latest'}]
            config['config']['Labels']['io.buildpacks.builder.metadata'] = canonical(value).decode()
        with self.assertRaises(ValueError): Fixture(edit_config=edit_conflict).capture()
        def edit_matching(arch, config):
            value = json.loads(config['config']['Labels']['io.buildpacks.builder.metadata'])
            value['images'] = [{'image': 'docker.io/paketobuildpacks/ubuntu-noble-run:latest'}]
            config['config']['Labels']['io.buildpacks.builder.metadata'] = canonical(value).decode()
        matched = Fixture(edit_config=edit_matching).capture()
        self.assertEqual(matched['native_run']['by_architecture']['amd64']['source'], 'images')
        self.assertEqual(matched['native_run']['declarations'][0]['reference'],
                         'docker.io/paketobuildpacks/ubuntu-noble-run:latest')

    def test_bounded_single_child_capture_and_missing_architecture(self):
        fixture = Fixture(); fixture.root_digest = fixture.children['amd64']
        value = fixture.capture(architectures=('amd64',))
        self.assertEqual(value['architectures'], ['amd64'])
        with self.assertRaises(ValueError): fixture.capture()
        fixture = Fixture(); root = json.loads(fixture.objects[fixture.root_digest]); root['manifests'].pop()
        raw = canonical(root); fixture.root_digest = digest(raw); fixture.objects[fixture.root_digest] = raw
        with self.assertRaises(ValueError): fixture.capture()

    def test_canonical_recipe_hash_ignores_comments_while_source_hash_covers_original_bytes(self):
        first = Fixture().capture()
        second = Fixture(recipe=b'# Additional upstream comment\n' + RECIPE).capture()
        self.assertEqual(first['recipe']['canonical_sha256'], second['recipe']['canonical_sha256'])
        self.assertNotEqual(first['recipe']['source_sha256'], second['recipe']['source_sha256'])


if __name__ == '__main__':
    unittest.main()
