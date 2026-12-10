"""Canonical blueprint schema tests; all producer graphs here are unit fixtures."""
import copy
import hashlib
import json
import os
import unittest
from unittest import mock

import bootstrap_blueprint as subject


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


# capability_id: rainbond.offline.bootstrap-blueprint
class BootstrapBlueprintTests(unittest.TestCase):
    def setUp(self):
        self.version = 'v6.13.0-release'
        self.roles = {'rbd-api': 'rbd-api', 'rbd-worker': 'rbd-worker', 'rbd-chaos': 'rbd-chaos', 'rbd-app-ui': 'rainbond'}
        sources = ('rainbond', 'rainbond-console', 'rainbond-ui', 'rainbond-operator', 'rainbond-chart')
        producer = {'repository': 'goodrain/rainbond', 'run_id': 11, 'attempt': 2,
                    'source_sha': digest('workflow')[:40], 'workflow_path': '.github/workflows/release.yml'}
        images = {role: {'image': 'docker.io/rainbond/' + role + ':' + self.version + '@sha256:' + digest(role)}
                  for role in ('rbd-api', 'rbd-worker', 'rbd-chaos', 'rbd-init-probe', 'rbd-mq',
                               'rainbond-operator', 'rainbond-ui', 'rainbond')}
        refs = [{'role': role, 'reference': row['image'], 'alias_of': None} for role, row in images.items()]
        refs += [{'role': role, 'reference': 'registry.mirror.example/goodrain/' + role + ':' + self.version
                  + '@sha256:' + digest(role + '-mirror-index'), 'alias_of': images[role]['image']}
                 for role in images if role != 'rainbond-ui']
        self.proof = {'schema_version': 2, 'kind': 'rainbond-normal-release-platform-producer', 'test_only': False,
            'tag': self.version, 'producer': producer, 'images': images, 'registry_refs': refs,
            'cnb_manifest_sha256': digest('cnb'), 'lock_sha256': digest('lock'),
            'source_origins': {name: {'kind': 'git', 'repository': 'https://github.com/goodrain/' + name,
                                      'commit': digest(name + '-source')[:40]} for name in sources}}
        self.expected = {'version': self.version, 'candidate_producer': producer,
            'producer_file_sha256': digest('original-producer-bytes'),
            'source_commits': {name: row['commit'] for name, row in self.proof['source_origins'].items()},
            'cnb_manifest_sha256': self.proof['cnb_manifest_sha256'], 'lock_sha256': self.proof['lock_sha256'],
            'registry_refs': refs}
        self.policy = {'namespace': 'rbd-system', 'release': 'rainbond',
            'pvc': {'name': 'acceptance-offline', 'access_modes': ['ReadWriteOnce'], 'storage_gi': 20,
                    'storage_class': '', 'storage_class_policy': 'existing-default'},
            'trust': {'config_map': 'rbd-offline-trust'},
            'image_selection': {'operator': 'primary', 'components': 'upgrade-feed', 'runner': 'candidate-api-primary'}}
        mirrors = {row['role']: row['reference'] for row in refs if row['alias_of'] is not None}
        self.upgrade = {component: mirrors[role] for component, role in self.roles.items()}
        self.entrypoints = self.ref('entrypoints.json')
        self.chart = self.ref('rainbond.tgz')
        self.trust_sha = digest('protected-public-trust-file')

    def ref(self, name):
        return {'kind': 'github_artifact', 'repository': 'goodrain/rainbond', 'run_id': 11, 'attempt': 2,
                'artifact_id': 22, 'name': 'original-candidate', 'file': name, 'sha256': digest(name), 'size': 128}

    def make(self, **changes):
        args = dict(expected=self.expected, proof=self.proof, policy=self.policy,
                    entrypoints_ref=self.entrypoints, chart_ref=self.chart, upgrade_images=self.upgrade,
                    public_trust_sha256=self.trust_sha)
        args.update(changes)
        return subject.make(**args)

    def validate(self, value, **changes):
        args = dict(expected=self.expected, proof=self.proof, public_trust_sha256=self.trust_sha,
                    entrypoints_ref=self.entrypoints, chart_ref=self.chart)
        args.update(changes)
        return subject.validate(value, **args)

    def test_make_roundtrip_uses_only_given_verified_inputs(self):
        value = self.make()
        self.assertIs(self.validate(value), value)
        self.assertEqual(value['kind'], 'rainbond-bootstrap-blueprint')
        self.assertEqual(value['schema_version'], 1)
        self.assertEqual(value['candidate_producer'], self.expected['candidate_producer'])
        self.assertEqual(value['source_commits'], self.expected['source_commits'])
        self.assertEqual(value['trust'], {'config_map': 'rbd-offline-trust', 'public_trust_sha256': self.trust_sha})
        self.assertEqual(value['values']['offlineUpgrade'], {'enabled': True, 'existingClaim': 'acceptance-offline',
            'storageGi': 20, 'storageClass': '', 'runnerImage': self.proof['images']['rbd-api']['image']})
        self.assertEqual(value['values']['operator'], {'image': self.proof['images']['rainbond-operator']['image']})
        self.assertEqual(value['values']['mqRetention'], {'enabled': True})
        for component, reference in self.upgrade.items():
            self.assertEqual(value['values']['Component'][component.replace('-', '_')], {'image': reference})
        value['source_commits']['rainbond'] = '0' * 40
        self.assertNotEqual(value['source_commits'], self.expected['source_commits'])

    def test_different_index_mirrors_are_allowed_only_by_exact_role_binding(self):
        value = self.make()
        for component, role in self.roles.items():
            self.assertNotEqual(self.upgrade[component].split('@')[1], self.proof['images'][role]['image'].split('@')[1])
        self.validate(value)
        for reference in (self.proof['images']['rbd-worker']['image'],
                          self.proof['images']['rbd-api']['image'].replace('docker.io', 'unlisted.example')):
            invalid = {**self.upgrade, 'rbd-api': reference}
            with self.subTest(reference=reference), self.assertRaises(ValueError): self.make(upgrade_images=invalid)
        bad = copy.deepcopy(self.proof)
        alias = next(row for row in bad['registry_refs'] if row['reference'] == self.upgrade['rbd-api'])
        alias['alias_of'] = self.proof['images']['rbd-worker']['image']
        with self.assertRaises(ValueError): self.make(proof=bad)

    def test_no_missing_selectors_unknown_policy_fields_or_future_identities(self):
        for key in ('operator', 'components', 'runner'):
            policy = copy.deepcopy(self.policy); policy['image_selection'].pop(key)
            with self.subTest(selector=key), self.assertRaises(ValueError): self.make(policy=policy)
        for section, key in ((None, 'token'), ('pvc', 'uid'), ('trust', 'public_trust_sha256'), ('image_selection', 'candidate_sha')):
            policy = copy.deepcopy(self.policy)
            (policy if section is None else policy[section])[key] = 'unit-unapproved-value'
            with self.subTest(key=key), self.assertRaises(ValueError): self.make(policy=policy)

    def test_header_and_proof_cannot_be_mixed_or_relabelled(self):
        value = self.make()
        for key, replacement in (('version', 'v6.12.0-release'), ('producer_file_sha256', '0' * 64),
                                 ('cnb_manifest_sha256', '0' * 64), ('lock_sha256', '0' * 64)):
            changed = copy.deepcopy(value); changed[key] = replacement
            with self.subTest(field=key), self.assertRaises(ValueError): self.validate(changed)
        for key in ('tag', 'lock_sha256', 'cnb_manifest_sha256'):
            proof = copy.deepcopy(self.proof); proof[key] = 'foreign'
            with self.subTest(proof_field=key), self.assertRaises(ValueError): self.make(proof=proof)
        expected = copy.deepcopy(self.expected); expected['source_commits'].pop('rainbond-chart')
        with self.assertRaises(ValueError): self.make(expected=expected)
        expected = copy.deepcopy(self.expected); expected['source_commits']['rainbond-chart'] = 'not-a-sha'
        with self.assertRaises(ValueError): self.make(expected=expected)

    def test_expected_runtime_fields_are_not_projected_into_static_blueprint(self):
        expected = {**self.expected, 'platform_proof': self.proof, 'runtime_only': {'observed_uid': 'unit-runtime-id'}}
        value = self.make(expected=expected)
        self.assertEqual(value, self.make())
        value['runtime_only'] = expected['runtime_only']
        with self.assertRaises(ValueError): self.validate(value, expected=expected)

    def test_header_and_proof_numeric_types_do_not_coerce(self):
        value = self.make()
        value['candidate_producer']['attempt'] = 2.0
        with self.assertRaises(ValueError): self.validate(value)
        proof = copy.deepcopy(self.proof); proof['schema_version'] = 2.0
        with self.assertRaises(ValueError): self.make(proof=proof)
        proof = copy.deepcopy(self.proof); proof['producer']['attempt'] = 2.0
        with self.assertRaises(ValueError): self.make(proof=proof)

    def test_original_typed_refs_are_same_candidate_and_caller_refs_stay_exact(self):
        self.validate(self.make())  # Same artifact for Chart and entrypoints is valid.
        for field, replacement in (('repository', 'other/repo'), ('run_id', 12), ('attempt', 1),
                                   ('sha256', 'invalid'), ('size', True)):
            reference = {**self.chart, field: replacement}
            with self.subTest(field=field), self.assertRaises(ValueError): self.make(chart_ref=reference)
        with self.assertRaises(ValueError): self.validate(self.make(), chart_ref={**self.chart, 'size': 128.0})
        reference = {**self.chart, 'file': 'another.tgz'}
        with self.assertRaises(ValueError): self.validate(self.make(), chart_ref=reference)

    def test_protected_trust_cannot_be_self_authorized(self):
        value = self.make()
        value['trust']['public_trust_sha256'] = '0' * 64
        with self.assertRaises(ValueError): self.validate(value)
        with self.assertRaises(ValueError): self.make(public_trust_sha256='not-a-sha')
        policy = copy.deepcopy(self.policy); policy['trust']['config_map'] = 'another-map'
        with self.assertRaises(ValueError): self.make(policy=policy)

    def test_pvc_policy_types_and_storage_class_are_explicit(self):
        for field, replacement in (('storage_gi', True), ('storage_gi', 0), ('access_modes', []),
                                   ('access_modes', ['ReadWriteOnce', 'ReadWriteMany']),
                                   ('access_modes', ['ReadOnlyMany']), ('name', 'invalid/name'), ('name', 'a..b'),
                                   ('name', 'a.-b'), ('name', 'a-.b'),
                                   ('storage_class_policy', 'create-new')):
            policy = copy.deepcopy(self.policy); policy['pvc'][field] = replacement
            with self.subTest(field=field), self.assertRaises(ValueError): self.make(policy=policy)
        policy = copy.deepcopy(self.policy); policy['pvc']['storage_class_policy'] = 'explicit-existing'
        with self.assertRaises(ValueError): self.make(policy=policy)
        policy['pvc']['storage_class'] = 'existing-fast'; policy['pvc']['access_modes'] = ['ReadWriteMany']
        value = self.make(policy=policy)
        self.assertEqual(value['values']['offlineUpgrade']['storageClass'], 'existing-fast')
        self.validate(value)
        policy['pvc']['storage_class_policy'] = 'existing-default'
        with self.assertRaises(ValueError): self.make(policy=policy)

    def origin_reader(self, value=None):
        value = self.make() if value is None else value
        body = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
        reference = {**self.ref('bootstrap-blueprint.json'), 'run_id': 33, 'attempt': 1, 'artifact_id': 44,
                     'name': 'controlled-blueprint', 'sha256': hashlib.sha256(body).hexdigest(), 'size': len(body)}
        core = self.expected['source_commits']['rainbond']
        class Reader:
            def __init__(self):
                self.raw = body; self.read_calls = 0
                self.artifact = {'id': 44, 'name': 'controlled-blueprint', 'expired': False,
                    'workflow_run': {'id': 33, 'head_sha': core}, 'size_in_bytes': len(body) + 100,
                    'created_at': '2020-01-02T00:03:00Z', 'digest': 'sha256:' + digest('unit-whole-artifact-identity')}
                self.run = {'id': 33, 'run_attempt': 1, 'head_sha': core, 'head_branch': 'main',
                    'status': 'completed', 'conclusion': 'success',
                    'run_started_at': '2020-01-02T00:01:00Z', 'updated_at': '2020-01-02T00:10:00Z',
                    'path': '.github/workflows/controlled-platform-publisher.yml',
                    'repository': {'full_name': 'goodrain/rainbond'}}
            def api(self, path):
                return copy.deepcopy(self.run if '/attempts/' in path else self.artifact)
            def read(self, ref):
                self.read_calls += 1
                return self.raw
        return Reader(), reference, value

    def load(self, reader, reference):
        return subject.load(reader, reference, self.expected, self.proof, public_trust_sha256=self.trust_sha)

    def test_loader_binds_actual_controlled_run_and_original_file_bytes(self):
        reader, reference, value = self.origin_reader()
        with mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': reader.run['path']}):
            self.assertEqual(self.load(reader, reference), value)
        self.assertEqual(reader.read_calls, 1)
        self.assertNotEqual(reference['run_id'], self.expected['candidate_producer']['run_id'])

    def test_loader_denies_inprogress_foreign_source_unapproved_path_and_expired_artifact(self):
        changes = [('run', 'status', 'in_progress'), ('run', 'conclusion', 'failure'),
                   ('run', 'head_branch', 'feature'), ('run', 'head_sha', '0' * 40),
                   ('run', 'run_attempt', 2), ('run', 'path', '.github/workflows/unapproved.yml'),
                   ('run', 'repository', {'full_name': 'foreign/repository'}),
                   ('artifact', 'expired', True), ('artifact', 'id', 45)]
        for group, field, replacement in changes:
            reader, reference, _ = self.origin_reader()
            allowed = reader.run['path']
            getattr(reader, group)[field] = replacement
            with self.subTest(field=field), mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': allowed}), self.assertRaises(ValueError):
                self.load(reader, reference)
            self.assertEqual(reader.read_calls, 0)
        reader, reference, _ = self.origin_reader()
        with mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': ''}), self.assertRaises(ValueError):
            self.load(reader, reference)
        self.assertEqual(reader.read_calls, 0)

    def test_loader_binds_artifact_upload_to_actual_requested_attempt_window(self):
        for case in ('old-attempt', 'after-finish', 'future', 'naive', 'reversed'):
            reader, reference, _ = self.origin_reader()
            if case == 'old-attempt':
                reference['attempt'] = 2; reader.run['run_attempt'] = 2
                reader.run['run_started_at'] = '2020-01-02T00:05:00Z'
            elif case == 'after-finish': reader.artifact['created_at'] = '2020-01-02T00:11:00Z'
            elif case == 'future': reader.run['updated_at'] = '9999-01-02T00:10:00Z'
            elif case == 'naive': reader.run['run_started_at'] = '2020-01-02T00:01:00'
            else: reader.run['updated_at'] = '2020-01-02T00:00:00Z'
            with self.subTest(case=case), mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': reader.run['path']}), self.assertRaises(ValueError):
                self.load(reader, reference)
            self.assertEqual(reader.read_calls, 0)

    def test_loader_rechecks_actual_artifact_digest_and_redacts_transport_errors(self):
        reader, reference, _ = self.origin_reader()
        original_read = reader.read
        def changed(ref):
            body = original_read(ref); reader.artifact['digest'] = 'sha256:' + '0' * 64
            return body
        reader.read = changed
        with mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': reader.run['path']}), self.assertRaises(ValueError):
            self.load(reader, reference)
        reader, reference, _ = self.origin_reader()
        def failure(_path): raise RuntimeError('unit-private-transport-fragment')
        reader.api = failure
        with self.assertRaises(ValueError) as raised: self.load(reader, reference)
        self.assertNotIn('unit-private-transport-fragment', str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)

    def test_loader_hash_duplicate_json_and_metadata_limit_are_closed(self):
        for case in ('hash', 'duplicate', 'nonfinite', 'oversize'):
            reader, reference, _ = self.origin_reader()
            if case == 'hash': reader.raw = b'unit-corrupt-source'
            elif case == 'duplicate':
                reader.raw = reader.raw[:-1] + b',"namespace":"rbd-system"}'
                reference.update(sha256=hashlib.sha256(reader.raw).hexdigest(), size=len(reader.raw))
            elif case == 'nonfinite':
                reader.raw = reader.raw.replace(b'"storageGi":20', b'"storageGi":NaN')
                self.assertIn(b'NaN', reader.raw)
                reference.update(sha256=hashlib.sha256(reader.raw).hexdigest(), size=len(reader.raw))
            else: reference['size'] = 8 * 1024**2 + 1
            with self.subTest(case=case), mock.patch.dict(os.environ, {'OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS': reader.run['path']}), self.assertRaises(ValueError):
                self.load(reader, reference)
            if case == 'oversize': self.assertEqual(reader.read_calls, 0)

    def test_values_no_runtime_state_and_storage_matches_pvc(self):
        for section, key in (('mqRetention', 'namespace_uid'), ('mqRetention', 'spec'),
                             ('operator', 'metadata'), ('offlineUpgrade', 'pod_uid')):
            value = self.make(); value['values'][section][key] = 'future-runtime-value'
            with self.subTest(key=key), self.assertRaises(ValueError): self.validate(value)
        value = self.make(); value['values']['Component']['rbd_mq'] = {'image': self.proof['images']['rbd-mq']['image']}
        with self.assertRaises(ValueError): self.validate(value)
        value = self.make(); value['values']['offlineUpgrade']['storageGi'] = 21
        with self.assertRaises(ValueError): self.validate(value)
        value = self.make(); value['values']['operator']['image'] = next(row['reference'] for row in self.proof['registry_refs']
            if row['role'] == 'rainbond-operator' and row['alias_of'] is not None)
        with self.assertRaises(ValueError): self.validate(value)


if __name__ == '__main__': unittest.main()
