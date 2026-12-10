"""Formal release accepts only the same candidate's real disconnected receipt."""
import copy
import tempfile
import unittest
from pathlib import Path

import formal_release_gate as gate
from dev_build_proof import canonical
from offline_per_run_test import Store
import upgrade_release_gate_test as upgrade_fixture


class FormalReleaseGateTests(unittest.TestCase):
    def fixture(self, directory, workflow='.github/workflows/release-613-acceptance.yml'):
        proof, _ = upgrade_fixture.UpgradeGateTests().fixture()
        candidate = {'repository': 'goodrain/rainbond', 'run_id': 500, 'attempt': 1,
                     'source_sha': '1' * 40, 'workflow_path': '.github/workflows/release.yml'}
        proof.update(producer=candidate, cnb_manifest_sha256='b' * 64, lock_sha256='c' * 64)
        proof['source_origins']['rainbond-chart'] = {'kind': 'git',
            'repository': 'https://github.com/goodrain/rainbond-chart', 'commit': '5' * 40}
        reference = {'repository': candidate['repository'], 'run_id': '500', 'run_attempt': 1,
            'workflow_source': candidate['source_sha'], 'version': proof['tag'], 'file_sha256': 'd' * 64}
        identity = dict(candidate, run_id=700, workflow_path=workflow)
        sources = {name: row['commit'] for name, row in proof['source_origins'].items()}
        binding = {'version': proof['tag'], 'candidate_producer': candidate,
            'producer_file_sha256': reference['file_sha256'], 'source_commits': sources,
            'cnb_manifest_sha256': proof['cnb_manifest_sha256'], 'lock_sha256': proof['lock_sha256'],
            'registry_refs': copy.deepcopy(proof['registry_refs']), 'entrypoints_sha256': 'e' * 64}
        store = Store(Path(directory) / 'store')
        store.run(700, head=identity['source_sha'], path=identity['workflow_path'], jobs=[
            {'id': 201 + i, 'name': name, 'run_id': 700, 'run_attempt': 1,
             'head_sha': identity['source_sha'], 'status': 'completed', 'conclusion': 'success'}
            for i, name in enumerate(('release-acceptance', 'acceptance (amd64)', 'acceptance (arm64)'))])
        documents = {'packages': {}, 'evidence': {}, 'children': {}}
        refs = {'packages': {}, 'evidence': {}, 'children': {}}
        for arch in ('amd64', 'arm64'):
            documents['packages'][arch] = {'schema_version': 1, 'kind': 'rainbond-release-package-set',
                **copy.deepcopy(binding), 'architecture': arch, 'producer': identity}
            refs['packages'][arch] = self.put(store, arch + '-packages', documents['packages'][arch])
            documents['evidence'][arch] = {'kind': 'rainbond-disconnected-runtime-evidence',
                'ready': True, 'platform_deployed': True, **{name: True for name in gate.CHECKS},
                'online_negative_cases_passed': True,
                'online_negative_required_cases': {'counterfactual_target_not_completed': True,
                    'rejected_upgrade_preserves_state': True},
                **copy.deepcopy(binding), 'architecture': arch}
            refs['evidence'][arch] = self.put(store, arch + '-evidence', documents['evidence'][arch],
                'evidence/runtime-result.json')
            documents['children'][arch] = {'schema_version': 1, 'kind': 'rainbond-disconnected-release-acceptance',
                **copy.deepcopy(binding), 'architecture': arch, 'producer': identity, 'platform_deployed': True,
                'test_only': False, 'ready': True, 'package_set_ref': refs['packages'][arch],
                'evidence_refs': [refs['evidence'][arch]], **{name: True for name in gate.CHECKS}}
            refs['children'][arch] = self.put(store, arch + '-acceptance', documents['children'][arch])
        receipt = {'schema_version': 1, 'kind': 'rainbond-release-acceptance', **copy.deepcopy(binding),
            'producer': identity, 'architectures': copy.deepcopy(refs['children']), 'ready': True, 'test_only': False}
        ref = self.put(store, 'release-acceptance', receipt)
        return ref, reference, proof, store, receipt, documents, refs

    def put(self, store, name, value, filename='receipt.json'):
        return store.add(name, {filename: canonical(value)}, run=700)[filename]

    # capability_id: rainbond.release.formal-disconnected-acceptance
    def test_both_architectures_require_real_candidate_bound_packages_and_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            ref, reference, proof, store, receipt, _, _ = self.fixture(directory)
            self.assertEqual(gate.validate_acceptance(ref, reference, proof, store.reader), receipt)

    def test_only_approved_main_workflow_and_all_actual_jobs_can_authorize(self):
        mutations = [('head_branch', 'old-green'), ('event', 'push'), ('head_sha', 'f' * 40),
                     ('path', '.github/workflows/arbitrary.yml'), ('conclusion', 'failure'), ('status', 'in_progress')]
        for key, value in mutations:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                ref, reference, proof, store, _, _, _ = self.fixture(directory)
                store.runs[700, 1][key] = value
                with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)
        for index in range(3):
            with self.subTest(job=index), tempfile.TemporaryDirectory() as directory:
                ref, reference, proof, store, _, _, _ = self.fixture(directory)
                store.job_rows[700, 1][index]['conclusion'] = 'skipped'
                with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_aggregate_binding_rejects_old_candidate_test_flags_and_missing_architecture(self):
        mutations = [lambda x: x.update(version='v0.0.0-release'), lambda x: x.update(test_only=True),
            lambda x: x.update(ready=False), lambda x: x.update(fixture_only=True),
            lambda x: x.update(execution_test_only=True), lambda x: x.update(producer_file_sha256='e' * 64),
            lambda x: x['source_commits'].update({'rainbond-chart': 'f' * 40}),
            lambda x: x['candidate_producer'].update(attempt=2), lambda x: x.update(cnb_manifest_sha256='e' * 64),
            lambda x: x.update(lock_sha256='e' * 64), lambda x: x['registry_refs'].pop(),
            lambda x: x['architectures'].pop('arm64'), lambda x: x['producer'].update(repository='example/rainbond'),
            lambda x: x['producer'].update(workflow_path='.github/workflows/not-acceptance.yml')]
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, _, _ = self.fixture(directory)
            for index, mutate in enumerate(mutations):
                with self.subTest(index=index):
                    value = copy.deepcopy(receipt); mutate(value)
                    ref = self.put(store, 'bad-aggregate-' + str(index), value)
                    with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_each_actual_check_is_mandatory_on_both_architectures(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, _ = self.fixture(directory)
            for arch in ('amd64', 'arm64'):
                for name in gate.CHECKS + ('platform_deployed', 'ready'):
                    with self.subTest(arch=arch, check=name):
                        child = copy.deepcopy(documents['children'][arch]); child[name] = False
                        aggregate = copy.deepcopy(receipt)
                        aggregate['architectures'][arch] = self.put(store, arch + '-' + name, child)
                        ref = self.put(store, arch + '-' + name + '-aggregate', aggregate)
                        with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_children_packages_and_evidence_cannot_claim_other_candidates_or_fixture_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, _ = self.fixture(directory)
            for layer in ('children', 'packages', 'evidence'):
                for key, value in [('architecture', 'amd64'), ('version', 'v0.0.0-release'),
                                   ('fixture_only', True), ('execution_test_only', True), ('test_only', True)]:
                    with self.subTest(layer=layer, key=key):
                        changed = copy.deepcopy(documents[layer]['arm64']); changed[key] = value
                        altered = self.put(store, 'bad-' + layer + '-' + key, changed,
                            'evidence/runtime-result.json' if layer == 'evidence' else 'receipt.json')
                        child = copy.deepcopy(documents['children']['arm64'])
                        if layer == 'children': child_ref = altered
                        else:
                            child['package_set_ref' if layer == 'packages' else 'evidence_refs'] = altered if layer == 'packages' else [altered]
                            child_ref = self.put(store, 'bad-child-' + layer + '-' + key, child)
                        aggregate = copy.deepcopy(receipt); aggregate['architectures']['arm64'] = child_ref
                        ref = self.put(store, 'bad-all-' + layer + '-' + key, aggregate)
                        with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_package_set_bytes_are_read_and_must_match_frozen_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, _ = self.fixture(directory)
            for key, value in [('kind', 'placeholder'), ('candidate_producer', {'claim': 'same'}),
                               ('cnb_manifest_sha256', 'e' * 64), ('lock_sha256', 'e' * 64)]:
                with self.subTest(key=key):
                    package = copy.deepcopy(documents['packages']['amd64']); package[key] = value
                    child = copy.deepcopy(documents['children']['amd64'])
                    child['package_set_ref'] = self.put(store, 'bad-package-' + key, package)
                    aggregate = copy.deepcopy(receipt); aggregate['architectures']['amd64'] = self.put(store, 'bad-package-child-' + key, child)
                    ref = self.put(store, 'bad-package-all-' + key, aggregate)
                    with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_every_ref_is_same_actual_acceptance_run_attempt_and_has_verified_original_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            ref, reference, proof, store, receipt, documents, refs = self.fixture(directory)
            for layer in ('children', 'packages', 'evidence'):
                for key, value in [('repository', 'other/rainbond'), ('run_id', 701), ('attempt', 2)]:
                    with self.subTest(layer=layer, key=key):
                        changed = copy.deepcopy(refs[layer]['amd64']); changed[key] = value
                        child = copy.deepcopy(documents['children']['amd64'])
                        if layer == 'children': child_ref = changed
                        else:
                            child['package_set_ref' if layer == 'packages' else 'evidence_refs'] = changed if layer == 'packages' else [changed]
                            child_ref = self.put(store, 'cross-child-' + layer + '-' + key, child)
                        aggregate = copy.deepcopy(receipt); aggregate['architectures']['amd64'] = child_ref
                        bad_ref = self.put(store, 'cross-all-' + layer + '-' + key, aggregate)
                        with self.assertRaises(ValueError): gate.validate_acceptance(bad_ref, reference, proof, store.reader)
            store.artifacts[ref['artifact_id']]['expired'] = True
            with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_evidence_cannot_be_absent_duplicated_or_only_a_boolean_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, refs = self.fixture(directory)
            for evidence in ([], [refs['evidence']['amd64']] * 2, [True]):
                child = copy.deepcopy(documents['children']['amd64']); child['evidence_refs'] = evidence
                aggregate = copy.deepcopy(receipt); aggregate['architectures']['amd64'] = self.put(store, 'missing-evidence-child', child)
                ref = self.put(store, 'missing-evidence-all', aggregate)
                with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_five_reviewed_sources_are_required_even_if_receipt_repeats_the_same_wrong_claim(self):
        for name in ('rainbond', 'rainbond-console', 'rainbond-ui', 'rainbond-operator', 'rainbond-chart'):
            with self.subTest(source=name), tempfile.TemporaryDirectory() as directory:
                ref, reference, proof, store, _, _, _ = self.fixture(directory)
                proof['source_origins'][name]['repository'] = 'https://github.com/unreviewed/' + name
                with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)


    def test_original_offline_main_acceptance_workflow_is_also_allowed_at_candidate_source(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, _, _ = self.fixture(directory, '.github/workflows/offline-main-acceptance.yml')
            ref = self.put(store, 'offline-main-acceptance', receipt)
            self.assertTrue(gate.validate_acceptance(ref, reference, proof, store.reader)['ready'])





    def test_entrypoint_manifest_hash_must_match_the_original_fetched_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            ref, reference, proof, store, receipt, _, _ = self.fixture(directory)
            self.assertTrue(gate.validate_acceptance(ref, reference, proof, store.reader,
                entrypoints_sha256='e' * 64)['ready'])
            with self.assertRaises(ValueError):
                gate.validate_acceptance(ref, reference, proof, store.reader, entrypoints_sha256='f' * 64)
            for index, value in enumerate((None, 'not-a-digest')):
                changed = copy.deepcopy(receipt)
                if value is None: changed.pop('entrypoints_sha256')
                else: changed['entrypoints_sha256'] = value
                bad_ref = self.put(store, 'entrypoint-missing-or-invalid-' + str(index), changed)
                with self.assertRaises(ValueError):
                    gate.validate_acceptance(bad_ref, reference, proof, store.reader)

    def test_children_and_original_runtime_cannot_claim_different_tested_entrypoints(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, _ = self.fixture(directory)
            for layer in ('children', 'evidence'):
                for value in (None, 'f' * 64):
                    with self.subTest(layer=layer, missing=value is None):
                        changed = copy.deepcopy(documents[layer]['amd64'])
                        if value is None: changed.pop('entrypoints_sha256')
                        else: changed['entrypoints_sha256'] = value
                        child = copy.deepcopy(documents['children']['amd64'])
                        if layer == 'children':
                            child_ref = self.put(store, 'other-entrypoints-child', changed)
                        else:
                            child['evidence_refs'] = [self.put(store, 'other-entrypoints-runtime', changed,
                                'evidence/runtime-result.json')]
                            child_ref = self.put(store, 'other-entrypoints-runtime-child', child)
                        aggregate = copy.deepcopy(receipt); aggregate['architectures']['amd64'] = child_ref
                        ref = self.put(store, 'other-entrypoints-all', aggregate)
                        with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_optional_package_or_diagnostic_entrypoint_hash_cannot_differ(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, refs = self.fixture(directory)
            for layer in ('packages', 'diagnostics'):
                child = copy.deepcopy(documents['children']['amd64'])
                if layer == 'packages':
                    changed = copy.deepcopy(documents['packages']['amd64']); changed['entrypoints_sha256'] = 'f' * 64
                    child['package_set_ref'] = self.put(store, 'other-package-entrypoints', changed)
                else:
                    diagnostic = {'kind': 'rainbond-upgrade-mysql-evidence-v1', 'platform_deployed': False,
                                  'entrypoints_sha256': 'f' * 64}
                    child['evidence_refs'] = [refs['evidence']['amd64'], self.put(store, 'other-db-entrypoints', diagnostic)]
                aggregate = copy.deepcopy(receipt); aggregate['architectures']['amd64'] = self.put(store, 'other-optional-child-' + layer, child)
                ref = self.put(store, 'other-optional-all-' + layer, aggregate)
                with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_runtime_record_must_independently_prove_every_child_check(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, _ = self.fixture(directory)
            mutations = [(name, False) for name in gate.CHECKS + ('ready', 'platform_deployed')]
            mutations += [('kind', 'a-placeholder-green-result'), ('architecture', 'amd64')]
            for name, value in mutations:
                with self.subTest(check=name):
                    runtime = copy.deepcopy(documents['evidence']['arm64']); runtime[name] = value
                    evidence_ref = self.put(store, 'runtime-failed-' + name, runtime, 'evidence/runtime-result.json')
                    child = copy.deepcopy(documents['children']['arm64']); child['evidence_refs'] = [evidence_ref]
                    aggregate = copy.deepcopy(receipt)
                    aggregate['architectures']['arm64'] = self.put(store, 'green-child-runtime-failed-' + name, child)
                    ref = self.put(store, 'green-all-runtime-failed-' + name, aggregate)
                    with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_exactly_one_original_runtime_file_is_required_and_diagnostics_cannot_replace_it(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, refs = self.fixture(directory)
            diagnostic = self.put(store, 'network-diagnostic', {'network_isolated': True})
            wrong_path = self.put(store, 'runtime-wrong-path', documents['evidence']['amd64'])
            duplicate = self.put(store, 'runtime-duplicate', documents['evidence']['amd64'], 'evidence/runtime-result.json')
            for index, evidence_refs in enumerate(([diagnostic], [wrong_path], [refs['evidence']['amd64'], duplicate])):
                child = copy.deepcopy(documents['children']['amd64']); child['evidence_refs'] = evidence_refs
                aggregate = copy.deepcopy(receipt)
                aggregate['architectures']['amd64'] = self.put(store, 'wrong-runtime-set-child-' + str(index), child)
                ref = self.put(store, 'wrong-runtime-set-all-' + str(index), aggregate)
                with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_database_only_evidence_does_not_replace_or_block_real_platform_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, refs = self.fixture(directory)
            database = {'kind': 'rainbond-upgrade-mysql-evidence-v1', 'database_only': True,
                        'platform_deployed': False, 'version': proof['tag'], 'actual_migration_executed': True}
            database_ref = self.put(store, 'actual-database-evidence', database)
            child = copy.deepcopy(documents['children']['amd64'])
            child['evidence_refs'] = [refs['evidence']['amd64'], database_ref]
            receipt['architectures']['amd64'] = self.put(store, 'with-database-child', child)
            ref = self.put(store, 'with-database-all', receipt)
            self.assertTrue(gate.validate_acceptance(ref, reference, proof, store.reader)['ready'])
            receipt['architectures']['amd64'] = database_ref
            ref = self.put(store, 'database-cannot-replace-child', receipt)
            with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_old_child_or_package_attempt_cannot_be_reused_by_new_aggregate(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, _ = self.fixture(directory)
            for layer in ('children', 'packages'):
                changed = copy.deepcopy(documents[layer]['amd64']); changed['producer']['attempt'] = 2
                child = copy.deepcopy(documents['children']['amd64'])
                altered = self.put(store, 'stale-attempt-' + layer, changed)
                if layer == 'children': child_ref = altered
                else:
                    child['package_set_ref'] = altered
                    child_ref = self.put(store, 'stale-attempt-child-' + layer, child)
                aggregate = copy.deepcopy(receipt); aggregate['architectures']['amd64'] = child_ref
                ref = self.put(store, 'stale-attempt-all-' + layer, aggregate)
                with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_wrong_candidate_producer_reference_cannot_be_repeated_into_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            ref, reference, proof, store, _, _, _ = self.fixture(directory)
            for key, value in [('repository', 'other/rainbond'), ('run_id', '499'), ('run_attempt', 2),
                               ('workflow_source', 'e' * 40), ('version', 'v0.0.0-release'), ('file_sha256', 'not-a-hash')]:
                with self.subTest(key=key):
                    changed = copy.deepcopy(reference); changed[key] = value
                    with self.assertRaises(ValueError): gate.validate_acceptance(ref, changed, proof, store.reader)
            for key, value in [('test_only', True), ('kind', 'rainbond-test-platform-producer'),
                               ('cnb_manifest_sha256', 'missing'), ('registry_refs', [])]:
                with self.subTest(key=key):
                    changed = copy.deepcopy(proof); changed[key] = value
                    with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, changed, store.reader)

    def test_ref_must_be_original_github_artifact_and_not_an_http_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            ref, reference, proof, store, _, _, _ = self.fixture(directory)
            public = {key: ref[key] for key in ('sha256', 'size')}
            public.update(kind='https', url='https://buildpack.rainbond.com/claimed-acceptance.json')
            with self.assertRaises(ValueError): gate.validate_acceptance(public, reference, proof, store.reader)
            for key, value in [('sha256', 'e' * 64), ('size', ref['size'] + 1)]:
                wrong = dict(ref, **{key: value})
                with self.assertRaises(ValueError): gate.validate_acceptance(wrong, reference, proof, store.reader)

    def test_raw_evidence_is_read_and_nested_fixture_claims_do_not_authorize(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, _ = self.fixture(directory)
            for index, value in enumerate(({}, {'steps': [{'fixture_only': True}]}, {'candidate_producer': {'run_id': 499}})):
                evidence_ref = self.put(store, 'empty-or-fixture-' + str(index), value, 'evidence/runtime-result.json')
                child = copy.deepcopy(documents['children']['amd64']); child['evidence_refs'] = [evidence_ref]
                aggregate = copy.deepcopy(receipt); aggregate['architectures']['amd64'] = self.put(store, 'fixture-child-' + str(index), child)
                ref = self.put(store, 'fixture-all-' + str(index), aggregate)
                with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)

    def test_duplicate_aggregate_job_or_child_architecture_cannot_stand_for_both_native_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, _, refs = self.fixture(directory)
            receipt['architectures']['arm64'] = refs['children']['amd64']
            ref = self.put(store, 'duplicate-architecture', receipt)
            with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)
            store.job_rows[700, 1].append(dict(store.job_rows[700, 1][0], id=300))
            with self.assertRaises(ValueError): gate.validate_acceptance(ref, reference, proof, store.reader)


    def test_unique_runtime_requires_exact_two_measured_online_negative_cases(self):
        changes = {
            'missing-passed': lambda r: r.pop('online_negative_cases_passed'),
            'failed-passed': lambda r: r.update(online_negative_cases_passed=False),
            'integer-passed': lambda r: r.update(online_negative_cases_passed=1),
            'missing-map': lambda r: r.pop('online_negative_required_cases'),
            'internal-name-only': lambda r: r.update(required_cases=r.pop('online_negative_required_cases')),
            'null-map': lambda r: r.update(online_negative_required_cases=None),
            'list-map': lambda r: r.update(online_negative_required_cases=[]),
            'missing-target-case': lambda r: r['online_negative_required_cases'].pop('counterfactual_target_not_completed'),
            'missing-rejection-case': lambda r: r['online_negative_required_cases'].pop('rejected_upgrade_preserves_state'),
            'failed-target-case': lambda r: r['online_negative_required_cases'].update(counterfactual_target_not_completed=False),
            'failed-rejection-case': lambda r: r['online_negative_required_cases'].update(rejected_upgrade_preserves_state=False),
            'integer-case': lambda r: r['online_negative_required_cases'].update(rejected_upgrade_preserves_state=1),
            'string-case': lambda r: r['online_negative_required_cases'].update(counterfactual_target_not_completed='true'),
            'extra-unit-case': lambda r: r['online_negative_required_cases'].update(patch_forbidden=True),
        }
        with tempfile.TemporaryDirectory() as directory:
            _, reference, proof, store, receipt, documents, _ = self.fixture(directory)
            for arch in ('amd64', 'arm64'):
                for name, change in changes.items():
                    with self.subTest(arch=arch, mutation=name):
                        runtime=copy.deepcopy(documents['evidence'][arch]);change(runtime)
                        child=copy.deepcopy(documents['children'][arch])
                        child['evidence_refs']=[self.put(store,arch+'-'+name+'-runtime',runtime,'evidence/runtime-result.json')]
                        aggregate=copy.deepcopy(receipt)
                        aggregate['architectures'][arch]=self.put(store,arch+'-'+name+'-child',child)
                        ref=self.put(store,arch+'-'+name+'-aggregate',aggregate)
                        with self.assertRaises(ValueError):gate.validate_acceptance(ref,reference,proof,store.reader)

    def test_online_summary_or_diagnostic_true_cannot_replace_missing_original_runtime_cases(self):
        with tempfile.TemporaryDirectory() as directory:
            _,reference,proof,store,receipt,documents,_=self.fixture(directory)
            claimed={'online_negative_cases_passed':True,'online_negative_required_cases':{
                'counterfactual_target_not_completed':True,'rejected_upgrade_preserves_state':True}}
            for arch in ('amd64','arm64'):
                runtime=copy.deepcopy(documents['evidence'][arch])
                runtime.pop('online_negative_cases_passed');runtime.pop('online_negative_required_cases')
                self.assertIs(runtime['negative_cases_passed'],True)
                child=copy.deepcopy(documents['children'][arch]);child.update(copy.deepcopy(claimed))
                diagnostic={'kind':'rainbond-browser-or-unit-evidence','native_executed':False,**copy.deepcopy(claimed)}
                child['evidence_refs']=[self.put(store,arch+'-old-runtime',runtime,'evidence/runtime-result.json'),
                    self.put(store,arch+'-non-native-diagnostic',diagnostic)]
                aggregate=copy.deepcopy(receipt);aggregate.update(copy.deepcopy(claimed))
                aggregate['architectures'][arch]=self.put(store,arch+'-claimed-child',child)
                ref=self.put(store,arch+'-claimed-aggregate',aggregate)
                with self.assertRaises(ValueError):gate.validate_acceptance(ref,reference,proof,store.reader)

    def test_measured_online_runtime_does_not_expand_child_or_aggregate_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            _,reference,proof,store,receipt,documents,refs=self.fixture(directory)
            self.assertNotIn('online_negative_cases_passed',receipt)
            for arch in ('amd64','arm64'):
                self.assertNotIn('online_negative_required_cases',documents['children'][arch])
            diagnostic={'kind':'rainbond-patch-forbidden-unit-evidence','native_executed':False}
            child=copy.deepcopy(documents['children']['amd64'])
            child['evidence_refs']=[refs['evidence']['amd64'],self.put(store,'unit-only-diagnostic',diagnostic)]
            receipt['architectures']['amd64']=self.put(store,'native-runtime-unit-diagnostic-child',child)
            ref=self.put(store,'native-runtime-unit-diagnostic-all',receipt)
            self.assertTrue(gate.validate_acceptance(ref,reference,proof,store.reader)['ready'])


if __name__ == '__main__':
    unittest.main()
