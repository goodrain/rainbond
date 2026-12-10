import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
spec = importlib.util.spec_from_file_location(
    'cnb_version_pair', Path(__file__).with_name('cnb_version_pair.py'))
pair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pair)

BUILDER = 'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder'
RUN = 'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-run'
LABEL = 'io.buildpacks.builder.metadata'
INDEX = 'application/vnd.oci.image.index.v1+json'
IMAGE = 'application/vnd.oci.image.manifest.v1+json'
CONFIG = 'application/vnd.oci.image.config.v1+json'
LAYER = 'application/vnd.oci.image.layer.v1.tar+gzip'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


class Registry:
    def __init__(self):
        self.manifests = {}
        self.blobs = {}
        self.reads = []

    def get_manifest(self, reference):
        self.reads.append(('manifest', reference))
        return self.manifests[reference]

    def get_blob(self, reference):
        self.reads.append(('blob', reference))
        return self.blobs[reference]

    def image(self, repository, tag, arches=('amd64', 'arm64'),
              run_reference=None, *, metadata=None, marker='original'):
        rows = []
        for arch in arches:
            labels = {'fixture.marker': marker}
            if run_reference is not None:
                labels[LABEL] = json.dumps({'images': [{'image': run_reference}]})
            if metadata is not None:
                labels[LABEL] = json.dumps(metadata)
            cfg = canonical({'os': 'linux', 'architecture': arch,
                             'config': {'Labels': labels, 'Env': ['TEST_ONLY=1']}})
            self.blobs[repository + '@' + digest(cfg)] = cfg
            manifest = canonical({'schemaVersion': 2, 'mediaType': IMAGE,
                'config': {'mediaType': CONFIG, 'digest': digest(cfg), 'size': len(cfg)},
                'layers': [{'mediaType': LAYER, 'digest': 'sha256:' + 'a' * 64, 'size': 10}]})
            self.manifests[repository + '@' + digest(manifest)] = manifest
            rows.append({'mediaType': IMAGE, 'digest': digest(manifest), 'size': len(manifest),
                         'platform': {'os': 'linux', 'architecture': arch}})
        root = canonical({'schemaVersion': 2, 'mediaType': INDEX, 'manifests': rows})
        self.manifests[repository + ':' + tag] = root
        self.manifests[repository + '@' + digest(root)] = root
        return root

    def root(self, repository, tag, value):
        raw = canonical(value)
        self.manifests[repository + ':' + tag] = raw
        self.manifests[repository + '@' + digest(raw)] = raw
        return raw


# capability_id: rainbond.release.cnb-version-pair-selection
class VersionPairTests(unittest.TestCase):
    def fixture(self, *, arches=('amd64', 'arm64'), run_arches=('amd64', 'arm64')):
        registry = Registry()
        registry.image(RUN, '0.4.0', run_arches)
        registry.image(BUILDER, '0.9.0', arches, RUN + ':0.4.0', marker='old')
        root = registry.image(BUILDER, '0.10.0', arches, RUN + ':0.4.0', marker='new')
        return registry, root

    def test_newest_qualified_builder_uses_only_its_standard_run_pointer(self):
        registry, root = self.fixture()
        registry.image(RUN, '99.0.0', marker='unrelated')
        seen = []
        def qualify(value):
            seen.append(copy.deepcopy(value))
            return True
        result = pair.select(BUILDER, ['latest', '0.9.0', '0.10.0', 'dev-100'], registry, qualify)
        self.assertEqual(result['version'], (0, 10, 0))
        self.assertEqual(result['builder']['reference'], BUILDER + ':0.10.0@' + digest(root))
        self.assertEqual(result['run']['reference'], RUN + ':0.4.0@' + digest(registry.manifests[RUN + ':0.4.0']))
        self.assertEqual(result['declared_run'], RUN + ':0.4.0')
        self.assertEqual(seen, [result])
        self.assertFalse(any(':99.0.0' in ref or ':latest' in ref for _, ref in registry.reads))
        self.assertEqual(registry.reads.count(('manifest', RUN + ':0.4.0')), 1)
        self.assertEqual(set(result['builder']['native']), {'amd64', 'arm64'})
        self.assertNotIn('Env', json.dumps(result))
        self.assertNotIn('verified', result)

    def test_equal_version_aliases_are_all_resolved_once_and_bound_to_one_root(self):
        registry, root = self.fixture()
        registry.manifests[BUILDER + ':v0.10.0'] = root
        result = pair.select(BUILDER, ['v0.10.0', '0.10.0', '0.10.0'], registry, lambda _: True)
        self.assertEqual(result['builder_aliases'], [
            BUILDER + ':0.10.0@' + digest(root), BUILDER + ':v0.10.0@' + digest(root)])
        for tag in ('0.10.0', 'v0.10.0'):
            self.assertEqual(registry.reads.count(('manifest', BUILDER + ':' + tag)), 1)

    def test_conflicting_same_version_aliases_abort_instead_of_choosing_lexically(self):
        registry, _ = self.fixture()
        registry.image(BUILDER, 'v0.10.0', run_reference=RUN + ':0.4.0', marker='conflict')
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.9.0', 'v0.10.0', '0.10.0'], registry, lambda _: True)
        self.assertNotIn(('manifest', BUILDER + ':0.9.0'), registry.reads)

    def test_false_qualification_skips_that_complete_pair_but_not_semantic_order(self):
        registry, _ = self.fixture()
        seen = []
        def qualify(value):
            seen.append(value['version'])
            return value['version'] == (0, 9, 0)
        result = pair.select(BUILDER, ['0.9.0', '0.10.0'], registry, qualify)
        self.assertEqual(seen, [(0, 10, 0), (0, 9, 0)])
        self.assertEqual(result['version'], (0, 9, 0))

    def test_declared_mutable_run_is_frozen_once_across_rejected_versions(self):
        registry, _ = self.fixture()
        def qualify(value):
            return value['version'] == (0, 9, 0)
        result = pair.select(BUILDER, ['0.9.0', '0.10.0'], registry, qualify)
        self.assertEqual(result['version'], (0, 9, 0))
        self.assertEqual(registry.reads.count(('manifest', RUN + ':0.4.0')), 1)

    def test_all_attempted_versions_share_one_total_metadata_budget(self):
        costs = []
        for tag in ('0.9.0', '0.10.0'):
            registry, _ = self.fixture()
            pair.select(BUILDER, [tag], registry, lambda _: True)
            costs.append(sum(len((registry.blobs if kind == 'blob' else registry.manifests)[ref])
                             for kind, ref in registry.reads))
        registry, _ = self.fixture()
        with patch.object(pair, 'TOTAL_METADATA_LIMIT', max(costs) + 1), self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.9.0', '0.10.0'], registry,
                        lambda value: value['version'] == (0, 9, 0))

    def test_qualifier_cannot_modify_the_verified_pair_to_return_different_refs(self):
        registry, root = self.fixture()
        def qualify(value):
            value['builder']['reference'] = 'evil.invalid/image:tag'
            value['run']['native'].clear()
            return True
        result = pair.select(BUILDER, ['0.10.0'], registry, qualify)
        self.assertEqual(result['builder']['reference'], BUILDER + ':0.10.0@' + digest(root))
        self.assertEqual(set(result['run']['native']), {'amd64', 'arm64'})

    def test_no_qualified_or_no_formal_version_raises_without_making_success(self):
        registry, _ = self.fixture()
        for tags in (['latest', 'dev'], ['0.10.0']):
            with self.subTest(tags=tags), self.assertRaises(ValueError):
                pair.select(BUILDER, tags, registry, lambda _: False)

    def test_qualifier_is_mandatory_literal_boolean_not_a_truthy_receipt(self):
        registry, _ = self.fixture()
        for qualifier in (None, False):
            with self.assertRaises(ValueError):
                pair.select(BUILDER, ['0.10.0'], registry, qualifier)
        self.assertEqual(registry.reads, [])
        for value in (None, 1, {'ready': True}, 'true'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                pair.select(BUILDER, ['0.10.0'], registry, lambda _: value)

    def test_qualifier_or_registry_errors_abort_and_do_not_try_older_version(self):
        registry, _ = self.fixture()
        def unavailable(_):
            raise RuntimeError('fixture provider unavailable')
        with self.assertRaises(RuntimeError):
            pair.select(BUILDER, ['0.9.0', '0.10.0'], registry, unavailable)
        self.assertNotIn(('manifest', BUILDER + ':0.9.0'), registry.reads)
        registry.reads.clear()
        del registry.manifests[BUILDER + ':0.10.0']
        with self.assertRaises(KeyError):
            pair.select(BUILDER, ['0.9.0', '0.10.0'], registry, lambda _: True)
        self.assertNotIn(('manifest', BUILDER + ':0.9.0'), registry.reads)

    def test_repository_is_the_explicit_canonical_noble_builder(self):
        registry, _ = self.fixture()
        for repository in ('evil.invalid/builder', RUN, BUILDER + ':1', None):
            with self.subTest(repository=repository), self.assertRaises(ValueError):
                pair.select(repository, ['0.10.0'], registry, lambda _: True)
        self.assertEqual(registry.reads, [])

    def test_external_or_wrong_repository_run_pointer_is_rejected_before_fetch(self):
        for reference in ('https://evil.invalid/run:1', 'evil.invalid/run:1',
                          'registry.cn-hangzhou.aliyuncs.com/other/run:1', BUILDER + ':1'):
            registry, _ = self.fixture()
            registry.image(BUILDER, '0.10.0', run_reference=reference)
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
            self.assertFalse(any(kind == 'manifest' and not ref.startswith(BUILDER)
                                 for kind, ref in registry.reads))

    def test_native_builder_configs_must_declare_exactly_the_same_original_run(self):
        registry, _ = self.fixture()
        raw = registry.manifests[BUILDER + ':0.10.0']
        root = json.loads(raw)
        arm = Registry()
        arm_root = arm.image(BUILDER, 'other', ('arm64',), RUN + ':0.5.0')
        registry.manifests.update(arm.manifests)
        registry.blobs.update(arm.blobs)
        root['manifests'][1] = json.loads(arm_root)['manifests'][0]
        registry.root(BUILDER, '0.10.0', root)
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        self.assertFalse(any(kind == 'manifest' and ref.startswith(RUN) for kind, ref in registry.reads))

    def test_run_architectures_must_cover_actual_builder_architectures(self):
        registry, _ = self.fixture(run_arches=('amd64',))
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        registry, _ = self.fixture(arches=('amd64',), run_arches=('amd64', 'arm64'))
        result = pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        self.assertEqual(result['builder']['architectures'], ['amd64'])
        self.assertEqual(result['run']['architectures'], ['amd64', 'arm64'])

    def test_original_pinned_run_reference_is_preserved_and_digest_verified(self):
        registry, _ = self.fixture()
        run_digest = digest(registry.manifests[RUN + ':0.4.0'])
        pinned = RUN + ':0.4.0@' + run_digest
        registry.manifests[pinned] = registry.manifests[RUN + ':0.4.0']
        registry.image(BUILDER, '0.10.0', run_reference=pinned)
        result = pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        self.assertEqual(result['run']['reference'], pinned)
        registry.manifests[pinned] = b'{}'
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)

    def test_config_bytes_and_index_descriptor_sizes_are_original(self):
        registry, _ = self.fixture()
        key = next(key for key in registry.blobs if key.startswith(BUILDER))
        registry.blobs[key] += b' '
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.9.0'], registry, lambda _: True)
        registry, _ = self.fixture()
        root = json.loads(registry.manifests[BUILDER + ':0.10.0'])
        root['manifests'][0]['size'] += 1
        registry.root(BUILDER, '0.10.0', root)
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)

    def test_platform_descriptor_must_match_native_config_and_duplicate_arch_rejected(self):
        registry, _ = self.fixture()
        root = json.loads(registry.manifests[BUILDER + ':0.10.0'])
        root['manifests'][0]['platform']['architecture'] = 'arm64'
        registry.root(BUILDER, '0.10.0', root)
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        registry, _ = self.fixture()
        root = json.loads(registry.manifests[BUILDER + ':0.10.0'])
        extra = Registry()
        extra_root = extra.image(BUILDER, 'extra', ('amd64',), RUN + ':0.4.0', marker='second-child')
        registry.manifests.update(extra.manifests)
        registry.blobs.update(extra.blobs)
        root['manifests'].append(json.loads(extra_root)['manifests'][0])
        registry.root(BUILDER, '0.10.0', root)
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)

    def test_metadata_must_be_standard_even_if_custom_pair_label_exists(self):
        registry, _ = self.fixture()
        registry.image(BUILDER, '0.10.0')
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)

    def test_attestation_subject_is_not_an_advertised_runnable_builder_platform(self):
        registry, _ = self.fixture()
        advertised = json.loads(registry.manifests[BUILDER + ':0.10.0'])
        native = advertised['manifests'][0]
        cfg = canonical({'os': 'unknown', 'architecture': 'unknown', 'config': {}})
        registry.blobs[BUILDER + '@' + digest(cfg)] = cfg
        attestation = canonical({'schemaVersion': 2, 'mediaType': IMAGE,
            'config': {'mediaType': CONFIG, 'digest': digest(cfg), 'size': len(cfg)},
            'layers': [], 'subject': {key: native[key] for key in ('mediaType', 'digest', 'size')}})
        registry.manifests[BUILDER + '@' + digest(attestation)] = attestation
        registry.root(BUILDER, '0.10.0', {'schemaVersion': 2, 'mediaType': INDEX, 'manifests': [
            {'mediaType': IMAGE, 'digest': digest(attestation), 'size': len(attestation),
             'platform': {'os': 'unknown', 'architecture': 'unknown'}}]})
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)

    def test_subject_first_and_runnable_first_discovery_have_the_same_native_set(self):
        registry, _ = self.fixture(arches=('amd64',))
        advertised = json.loads(registry.manifests[BUILDER + ':0.10.0'])
        native = advertised['manifests'][0]
        cfg = canonical({'os': 'unknown', 'architecture': 'unknown', 'config': {}})
        registry.blobs[BUILDER + '@' + digest(cfg)] = cfg
        attestation = canonical({'schemaVersion': 2, 'mediaType': IMAGE,
            'config': {'mediaType': CONFIG, 'digest': digest(cfg), 'size': len(cfg)},
            'layers': [], 'subject': {key: native[key] for key in ('mediaType', 'digest', 'size')}})
        registry.manifests[BUILDER + '@' + digest(attestation)] = attestation
        attestation_row = {'mediaType': IMAGE, 'digest': digest(attestation), 'size': len(attestation),
                           'platform': {'os': 'unknown', 'architecture': 'unknown'}}
        natives = []
        for children in ([attestation_row, native], [native, attestation_row]):
            registry.root(BUILDER, '0.10.0', {'schemaVersion': 2, 'mediaType': INDEX,
                                            'manifests': children})
            result = pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
            natives.append(result['builder']['native'])
            self.assertEqual(result['builder']['architectures'], ['amd64'])
        self.assertEqual(natives[0], natives[1])

    def test_platform_qualified_nested_index_is_rejected_instead_of_inferred(self):
        registry, _ = self.fixture(arches=('amd64',))
        nested = registry.manifests[BUILDER + ':0.10.0']
        registry.root(BUILDER, '0.10.0', {'schemaVersion': 2, 'mediaType': INDEX, 'manifests': [
            {'mediaType': INDEX, 'digest': digest(nested), 'size': len(nested),
             'platform': {'os': 'linux', 'architecture': 'arm64'}}]})
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)

    def test_layers_are_validated_as_descriptors_and_never_read(self):
        registry, _ = self.fixture()
        result = pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        for kind, reference in registry.reads:
            if kind == 'blob':
                self.assertNotEqual(reference.rsplit('@', 1)[1], 'sha256:' + 'a' * 64)
        self.assertTrue(result['builder']['metadata_digests'])

    def test_index_metadata_and_total_pair_reads_are_bounded(self):
        registry, _ = self.fixture()
        root = json.loads(registry.manifests[BUILDER + ':0.10.0'])
        root['manifests'] *= 129
        registry.root(BUILDER, '0.10.0', root)
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        registry, _ = self.fixture()
        with patch.object(pair, 'METADATA_LIMIT', 128), self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        with patch.object(pair, 'TOTAL_METADATA_LIMIT', 1000), self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)

    def test_malformed_original_json_and_remote_descriptor_urls_are_rejected(self):
        registry, _ = self.fixture()
        registry.manifests[BUILDER + ':0.10.0'] = b'{"schemaVersion":2,"schemaVersion":2}'
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)
        registry, _ = self.fixture()
        root = json.loads(registry.manifests[BUILDER + ':0.10.0'])
        root['manifests'][0]['urls'] = ['https://evil.invalid/child']
        registry.root(BUILDER, '0.10.0', root)
        with self.assertRaises(ValueError):
            pair.select(BUILDER, ['0.10.0'], registry, lambda _: True)


if __name__ == '__main__':
    unittest.main()
