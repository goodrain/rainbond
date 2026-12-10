"""Reject unbound or incomplete formal acceptance artifacts before aggregation."""
import copy
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance_receipt as receipt


def raw(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


class Reader:
    def __init__(self):
        self.files = {}
        self.runs = {}
        self.artifacts = {}

    def read(self, reference):
        return self.files[reference['artifact_id'], reference['file']]

    def records(self, identity):
        return self.runs[identity['run_id'], identity['attempt']]

    def add(self, identity, name, files):
        identifier = len(self.artifacts) + 100
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w') as archive:
            for filename, body in files.items():
                archive.writestr(filename, body)
                self.files[identifier, filename] = body
        body = output.getvalue()
        self.artifacts[identifier] = {'id': identifier, 'name': name, 'expired': False,
            'workflow_run': {'id': identity['run_id'], 'head_sha': identity['source_sha']},
            'size_in_bytes': len(body), 'digest': 'sha256:' + hashlib.sha256(body).hexdigest(), '_body': body}
        return {filename: {'kind': 'github_artifact', 'repository': identity['repository'],
            'run_id': identity['run_id'], 'attempt': identity['attempt'], 'artifact_id': identifier,
            'name': name, 'file': filename, 'sha256': hashlib.sha256(value).hexdigest(), 'size': len(value)}
            for filename, value in files.items()}

    def api(self, path):
        identifier = int(path.split('/artifacts/')[1].split('/')[0])
        item = self.artifacts[identifier]
        if path.endswith('/zip'):
            return {'redirect': 'https://test.actions.githubusercontent.com/' + str(identifier)}
        return {key: value for key, value in item.items() if key != '_body'}

    def public(self, url, limit):
        return self.artifacts[int(url.rsplit('/', 1)[1])]['_body']


class AcceptanceReceiptTests(unittest.TestCase):
    def setUp(self):
        # The entrypoint producer helper has its own original-artifact tests.
        patcher = patch.object(receipt, '_entrypoints_sha256', return_value='e' * 64, create=True)
        self.entrypoints_hash = patcher.start()
        self.addCleanup(patcher.stop)

    def fixture(self):
        reader = Reader()
        candidate = {'repository': 'goodrain/rainbond', 'run_id': 500, 'attempt': 1,
            'source_sha': '1' * 40, 'workflow_path': '.github/workflows/release.yml'}
        identity = dict(candidate, run_id=700, workflow_path=receipt.WORKFLOW)
        sources = {name: {'kind': 'git', 'repository': 'https://github.com/goodrain/' + name,
                         'commit': str(index) * 40}
                   for index, name in enumerate(receipt.SOURCE_REPOSITORIES, 1)}
        primary = [{'role': role, 'reference': 'docker.io/rainbond/' + role + ':v6.13.0-release@sha256:' + 'a' * 64,
                    'alias_of': None} for role in receipt.ROLES.values()]
        references = primary + [dict(item, reference=item['reference'].replace('docker.io/rainbond/',
            'registry.cn-hangzhou.aliyuncs.com/goodrain/'), alias_of=item['reference'])
            for item in primary if item['role'] != 'rainbond-ui']
        proof = {'schema_version': 2, 'kind': 'rainbond-normal-release-platform-producer',
                 'test_only': False, 'tag': 'v6.13.0-release', 'producer': candidate,
                 'source_origins': sources, 'cnb_manifest_sha256': 'b' * 64,
                 'lock_sha256': 'c' * 64, 'registry_refs': references}
        native_jobs = {role + '/' + arch: index for index, (role, arch) in enumerate(
            ((role, arch) for role in receipt.ROLES.values() for arch in receipt.ARCHES), 1)}
        native_rows = [self.job(index, 'native-' + component + '-' + arch, candidate)
                       for index, (component, arch) in enumerate(
                       ((component, arch) for component in receipt.ROLES for arch in receipt.ARCHES), 1)]
        reader.runs[500, 1] = self.records(candidate, native_rows + [self.job(50, 'producer-receipt', candidate)], completed=True)
        producer_ref = reader.add(candidate, 'release-producer-receipt-500', {'release-provenance.json': raw(proof)})['release-provenance.json']
        reference = {'schema_version': 1, 'repository': candidate['repository'], 'run_id': '500',
            'run_attempt': 1, 'workflow_source': candidate['source_sha'], 'artifact_id': producer_ref['artifact_id'],
            'artifact_name': producer_ref['name'], 'file_name': producer_ref['file'],
            'file_sha256': producer_ref['sha256'], 'size': producer_ref['size'], 'version': proof['tag'],
            'offline_inputs': {'platform': {'producer': candidate, 'native_jobs': native_jobs, 'provenance': producer_ref}}}
        encoded = receipt.encode(reference)
        binding = {'version': proof['tag'], 'candidate_producer': candidate, 'producer_file_sha256': producer_ref['sha256'],
            'source_commits': {name: value['commit'] for name, value in sources.items()},
            'cnb_manifest_sha256': proof['cnb_manifest_sha256'], 'lock_sha256': proof['lock_sha256'],
            'registry_refs': references, 'entrypoints_sha256': 'e' * 64}
        reader.runs[700, 1] = self.records(identity, [
            self.job(201, 'acceptance (amd64)', identity), self.job(202, 'acceptance (arm64)', identity),
            self.job(203, 'release-acceptance', identity, completed=False)])
        env = {'GITHUB_REPOSITORY': identity['repository'], 'GITHUB_RUN_ID': '700', 'GITHUB_RUN_ATTEMPT': '1',
               'GITHUB_SHA': identity['source_sha'], 'GITHUB_WORKFLOW_SHA': identity['source_sha'],
               'GITHUB_JOB': 'release-acceptance', 'GITHUB_EVENT_NAME': 'workflow_dispatch'}
        parts = {}
        documents = {}
        for architecture in receipt.ARCHES:
            package = {'schema_version': 1, 'kind': 'rainbond-release-package-set', **copy.deepcopy(binding),
                'architecture': architecture, 'producer': identity}
            evidence = {'architecture': architecture, 'version': binding['version'], 'network_isolated': True}
            draft = {'schema_version': 1, 'kind': 'rainbond-disconnected-release-acceptance', **copy.deepcopy(binding),
                'producer': identity, 'architecture': architecture, 'ready': True, 'test_only': False,
                'platform_deployed': True, **{key: True for key in receipt.CHECKS}}
            runtime = {'schema_version': 1, 'kind': 'rainbond-disconnected-runtime-evidence', **copy.deepcopy(binding),
                'architecture': architecture, 'producer': identity, 'ready': True, 'test_only': False, 'platform_deployed': True,
                'online_negative_cases_passed': True,
                'online_negative_required_cases': {name: True for name in receipt.ONLINE_CASES},
                **{key: True for key in receipt.CHECKS}}
            files = {'child-draft.json': raw(draft), 'package-set.json': raw(package),
                     'evidence/network.json': raw(evidence), 'evidence/runtime-result.json': raw(runtime)}
            refs = reader.add(identity, 'evidence-' + architecture, files)
            child = dict(draft, package_set_ref=refs['package-set.json'],
                         evidence_refs=[refs['evidence/network.json'], refs['evidence/runtime-result.json']])
            parts[architecture] = reader.add(identity, 'child-' + architecture, {'child.json': raw(child)})['child.json']
            documents[architecture] = {'child': child, 'draft': draft, 'package': package, 'evidence': evidence,
                                       'runtime': runtime, 'refs': refs, 'files': files}
        return encoded, reader, env, identity, parts, documents, reference, proof

    @staticmethod
    def job(identifier, name, identity, completed=True):
        return {'id': identifier, 'name': name, 'run_id': identity['run_id'], 'run_attempt': identity['attempt'],
            'head_sha': identity['source_sha'], 'status': 'completed' if completed else 'in_progress',
            'conclusion': 'success' if completed else None}

    @staticmethod
    def records(identity, jobs, completed=False):
        return {'run': {'id': identity['run_id'], 'run_attempt': identity['attempt'], 'head_sha': identity['source_sha'],
            'path': identity['workflow_path'], 'repository': {'full_name': identity['repository']},
            'head_branch': 'main', 'event': 'workflow_dispatch', 'status': 'completed' if completed else 'in_progress',
            'conclusion': 'success' if completed else None}, 'jobs': jobs}

    # capability_id: rainbond.upgrade-validation.immutable-acceptance-receipt
    def test_original_runtime_cannot_borrow_missing_online_cases_from_other_checks(self):
        _, _, _, _, _, documents, _, _ = self.fixture()
        document = documents['amd64']; value = copy.deepcopy(document['runtime'])
        binding = {key: value[key] for key in ('version', 'candidate_producer', 'producer_file_sha256', 'source_commits',
                   'cnb_manifest_sha256', 'lock_sha256', 'registry_refs', 'entrypoints_sha256')}
        for changed in ({}, {'online_negative_cases_passed': True, 'online_negative_required_cases': {}},
                        {'online_negative_cases_passed': True, 'online_negative_required_cases': {
                            'counterfactual_target_not_completed': True, 'rejected_upgrade_preserves_state': 1}}):
            altered = {key: item for key, item in value.items() if not key.startswith('online_negative')}
            altered.update(changed)
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                receipt._runtime(altered, document['child'], binding, 'amd64')

    def test_successful_architectures_assemble_while_the_aggregate_is_still_running(self):
        encoded, reader, env, identity, parts, _, _, _ = self.fixture()
        value = receipt.assemble(encoded, parts, env, reader)
        self.assertEqual(value['kind'], 'rainbond-release-acceptance')
        self.assertEqual(value['architectures'], parts)
        self.assertEqual(value['producer'], identity)
        self.assertTrue(value['ready'])

    def test_no_assembly_without_two_successful_exact_jobs_and_main_dispatch(self):
        for key, changed in [('head_branch', 'dev'), ('event', 'push'), ('head_sha', 'f' * 40),
                             ('path', '.github/workflows/other.yml'), ('status', 'completed')]:
            with self.subTest(key=key):
                encoded, reader, env, _, parts, _, _, _ = self.fixture()
                reader.runs[700, 1]['run'][key] = changed
                with self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)
        for index in range(3):
            encoded, reader, env, _, parts, _, _, _ = self.fixture()
            reader.runs[700, 1]['jobs'][index]['conclusion'] = 'skipped'
            with self.subTest(job=index), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_original_native16_candidate_is_read_and_rechecked(self):
        for key, value in [('head_branch', 'dev'), ('conclusion', 'failure'), ('status', 'in_progress')]:
            encoded, reader, env, _, parts, _, _, _ = self.fixture()
            reader.runs[500, 1]['run'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)
        encoded, reader, env, _, parts, _, reference, _ = self.fixture()
        source_ref = reference['offline_inputs']['platform']['provenance']
        reader.files[source_ref['artifact_id'], source_ref['file']] += b' '
        with self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)
        encoded, reader, env, _, parts, _, _, _ = self.fixture()
        reader.runs[500, 1]['jobs'][0]['conclusion'] = 'failure'
        with self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_failed_checks_fixture_flags_and_unbound_evidence_cannot_be_sealed(self):
        for name in (*receipt.CHECKS, 'ready', 'platform_deployed'):
            with self.subTest(check=name), tempfile.TemporaryDirectory() as temporary:
                encoded, reader, env, identity, _, documents, _, _ = self.fixture()
                data = documents['amd64']; data['draft'][name] = False
                files = dict(data['files'], **{'child-draft.json': raw(data['draft'])})
                refs = reader.add(identity, 'bad-check', files)
                self.write_files(temporary, files)
                with self.assertRaises(ValueError): receipt.seal(encoded, temporary, refs['child-draft.json']['artifact_id'], 'bad-check', env, reader)
        for layer in ('draft', 'package', 'evidence'):
            with self.subTest(layer=layer), tempfile.TemporaryDirectory() as temporary:
                encoded, reader, env, identity, _, documents, _, _ = self.fixture()
                data = documents['amd64']; data[layer]['fixture_only'] = True
                files = {'child-draft.json': raw(data['draft']), 'package-set.json': raw(data['package']),
                         'evidence/network.json': raw(data['evidence']), 'evidence/runtime-result.json': raw(data['runtime'])}
                refs = reader.add(identity, 'fixture', files)
                self.write_files(temporary, files)
                with self.assertRaises(ValueError): receipt.seal(encoded, temporary, refs['child-draft.json']['artifact_id'], 'fixture', env, reader)

    def test_seal_uses_immutable_uploaded_bytes_and_bind_rereads_them(self):
        with tempfile.TemporaryDirectory() as temporary:
            encoded, reader, env, _, _, documents, _, _ = self.fixture()
            data = documents['amd64']; self.write_files(temporary, data['files'])
            identifier = data['refs']['child-draft.json']['artifact_id']
            value = receipt.seal(encoded, temporary, identifier, 'evidence-amd64', env, reader)
            self.assertEqual(value['package_set_ref'], data['refs']['package-set.json'])
            self.assertIn(data['refs']['evidence/network.json'], value['evidence_refs'])
            bound = receipt.bind(temporary, identifier, 'evidence-amd64', 'package-set.json', env, reader)
            self.assertEqual(bound, data['refs']['package-set.json'])
            Path(temporary, 'package-set.json').write_text('{}')
            with self.assertRaises(ValueError): receipt.seal(encoded, temporary, identifier, 'evidence-amd64', env, reader)
            with self.assertRaises(ValueError): receipt.bind(temporary, identifier, 'evidence-amd64', 'package-set.json', env, reader)

    def test_cross_run_architecture_drift_and_any_raw_identity_drift_are_rejected(self):
        for key, changed in [('repository', 'other/rainbond'), ('run_id', 701), ('attempt', 2)]:
            encoded, reader, env, _, parts, _, _, _ = self.fixture()
            parts['arm64'][key] = changed
            with self.subTest(key=key), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)
        for layer, field, changed in [('child', 'architecture', 'amd64'), ('child', 'producer_file_sha256', 'f' * 64),
                                     ('package', 'lock_sha256', 'f' * 64), ('evidence', 'architecture', 'amd64')]:
            encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
            docs['arm64'][layer][field] = changed
            child = docs['arm64']['child']
            if layer != 'child':
                item = reader.add(identity, 'drift-' + layer, {'value.json': raw(docs['arm64'][layer])})['value.json']
                child['package_set_ref' if layer == 'package' else 'evidence_refs'] = item if layer == 'package' else [item]
            parts['arm64'] = reader.add(identity, 'drift-child', {'child.json': raw(child)})['child.json']
            with self.subTest(layer=layer, field=field), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_missing_or_duplicate_evidence_cannot_authorize_assembly(self):
        for evidence in ([], [True], None):
            encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
            child = docs['amd64']['child']; child['evidence_refs'] = evidence
            parts['amd64'] = reader.add(identity, 'empty-evidence', {'child.json': raw(child)})['child.json']
            with self.subTest(evidence=evidence), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)
        encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
        child = docs['amd64']['child']; child['evidence_refs'] *= 2
        parts['amd64'] = reader.add(identity, 'duplicate-evidence', {'child.json': raw(child)})['child.json']
        with self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_candidate_reference_and_five_source_origins_cannot_be_relabeled(self):
        for key, changed in [('file_sha256', 'f' * 64), ('run_attempt', 2), ('artifact_id', 999),
                             ('file_name', 'other.json'), ('size', 1), ('version', 'v0.0.0-release'),
                             ('run_attempt', True), ('schema_version', True)]:
            encoded, reader, env, _, parts, _, reference, _ = self.fixture()
            reference[key] = changed
            with self.subTest(key=key), self.assertRaises(ValueError): receipt.assemble(receipt.encode(reference), parts, env, reader)
        for source in receipt.SOURCE_REPOSITORIES:
            encoded, reader, env, _, parts, _, reference, proof = self.fixture()
            proof['source_origins'][source]['repository'] = 'https://github.com/other/' + source
            original = reader.add(proof['producer'], 'new-producer', {'release-provenance.json': raw(proof)})['release-provenance.json']
            reference.update(artifact_id=original['artifact_id'], artifact_name=original['name'], file_sha256=original['sha256'], size=original['size'])
            reference['offline_inputs']['platform']['provenance'] = original
            with self.subTest(source=source), self.assertRaises(ValueError): receipt.assemble(receipt.encode(reference), parts, env, reader)

    def test_local_run_missing_identity_or_wrong_source_cannot_emit_receipts(self):
        for key, changed in [('GITHUB_RUN_ID', '0'), ('GITHUB_RUN_ATTEMPT', '01'), ('GITHUB_REPOSITORY', 'other/rainbond'),
                             ('GITHUB_EVENT_NAME', 'push'), ('GITHUB_WORKFLOW_SHA', 'f' * 40), ('GITHUB_JOB', 'shell')]:
            encoded, reader, env, _, parts, _, _, _ = self.fixture()
            env[key] = changed
            with self.subTest(key=key), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)
        encoded, reader, env, _, parts, _, _, _ = self.fixture()
        env.update(GITHUB_SHA='f' * 40, GITHUB_WORKFLOW_SHA='f' * 40)
        with self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_original_artifact_metadata_and_zip_bytes_are_checked_before_seal(self):
        for key, changed in [('expired', True), ('name', 'other'), ('size_in_bytes', 1),
                             ('digest', 'sha256:' + '0' * 64), ('workflow_run', {'id': 701, 'head_sha': '1' * 40})]:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as temporary:
                encoded, reader, env, _, _, docs, _, _ = self.fixture()
                data = docs['amd64']; self.write_files(temporary, data['files'])
                identifier = data['refs']['child-draft.json']['artifact_id']
                reader.artifacts[identifier][key] = changed
                with self.assertRaises(ValueError): receipt.seal(encoded, temporary, identifier, 'evidence-amd64', env, reader)
        with tempfile.TemporaryDirectory() as temporary:
            encoded, reader, env, identity, _, docs, _, _ = self.fixture()
            files = dict(docs['amd64']['files'], **{'unexpected.json': raw({'unexpected': True})})
            refs = reader.add(identity, 'unexpected', files); self.write_files(temporary, files)
            with self.assertRaises(ValueError): receipt.seal(encoded, temporary, refs['child-draft.json']['artifact_id'], 'unexpected', env, reader)

    def test_child_cannot_supply_its_own_refs_or_local_symlink_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            encoded, reader, env, identity, _, docs, _, _ = self.fixture()
            files = dict(docs['amd64']['files'], **{'child-draft.json': raw(docs['amd64']['child'])})
            refs = reader.add(identity, 'self-refs', files); self.write_files(temporary, files)
            with self.assertRaises(ValueError): receipt.seal(encoded, temporary, refs['child-draft.json']['artifact_id'], 'self-refs', env, reader)
        with tempfile.TemporaryDirectory() as temporary:
            encoded, reader, env, _, _, docs, _, _ = self.fixture()
            data = docs['amd64']; self.write_files(temporary, data['files'])
            evidence = Path(temporary, 'evidence/network.json'); original = evidence.read_bytes(); evidence.unlink()
            Path(temporary, 'untrusted.json').write_bytes(original); evidence.symlink_to('../untrusted.json')
            with self.assertRaises(ValueError): receipt.seal(encoded, temporary, data['refs']['child-draft.json']['artifact_id'], 'evidence-amd64', env, reader)

    def test_cli_assembles_seals_binds_and_refuses_overwrites(self):
        with tempfile.TemporaryDirectory() as temporary:
            encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
            root = Path(temporary)
            (root / 'parts.json').write_bytes(raw(parts))
            self.write_files(root / 'evidence-upload', docs['amd64']['files'])
            identifier = docs['amd64']['refs']['child-draft.json']['artifact_id']
            with patch.dict(receipt.os.environ, env, clear=True), patch.object(receipt.offline_inputs, 'Resolver', return_value=reader):
                receipt.main(['assemble', '--producer-ref-ap', encoded, '--parts', str(root / 'parts.json'), '--output', str(root / 'aggregate.json')])
                aggregate = json.loads((root / 'aggregate.json').read_bytes())
                self.assertEqual(aggregate['producer'], identity)
                with self.assertRaises(ValueError):
                    receipt.main(['assemble', '--producer-ref-ap', encoded, '--parts', str(root / 'parts.json'), '--output', str(root / 'aggregate.json')])
                receipt.main(['seal', '--producer-ref-ap', encoded, '--directory', str(root / 'evidence-upload'),
                    '--artifact-id', str(identifier), '--artifact-name', 'evidence-amd64', '--output', str(root / 'child.json')])
                child = json.loads((root / 'child.json').read_bytes())
                self.assertEqual(child['package_set_ref'], docs['amd64']['refs']['package-set.json'])
                reader.add(identity, 'sealed-child', {'child.json': (root / 'child.json').read_bytes()})
                latest = max(reader.artifacts)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    receipt.main(['bind', '--directory', str(root), '--artifact-id', str(latest),
                        '--artifact-name', 'sealed-child', '--output-ref', str(root / 'child-ref.json')])
                bound = json.loads((root / 'child-ref.json').read_bytes())
                self.assertEqual(receipt.offline_wire.decode_ref(output.getvalue().strip()), bound)

    def test_duplicate_json_field_and_unbounded_ref_cannot_override_an_observation(self):
        with self.assertRaises(ValueError): receipt._json(b'{"ready":false,"ready":true}')
        encoded, reader, env, _, parts, _, _, _ = self.fixture()
        parts['arm64']['size'] = receipt.MAX_METADATA + 1
        with self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)
        for key, changed in [('schema_version', True), ('producer', {'repository': 'goodrain/rainbond', 'run_id': 700,
                             'attempt': True, 'source_sha': '1' * 40, 'workflow_path': receipt.WORKFLOW})]:
            encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
            child = docs['amd64']['child']; child[key] = changed
            parts['amd64'] = reader.add(identity, 'boolean-identity', {'child.json': raw(child)})['child.json']
            with self.subTest(key=key), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_seal_requires_successful_original_runtime_not_database_or_closure_evidence(self):
        mutations = [(None, None), ('kind', 'rainbond-offline-native-consumer'),
                     ('kind', 'rainbond-upgrade-mysql-evidence-v1'), ('ready', False), ('platform_deployed', False),
                     ('database_only', True), ('schema_version', True),
                     *((name, False) for name in receipt.CHECKS)]
        for key, changed in mutations:
            with self.subTest(key=key, changed=changed), tempfile.TemporaryDirectory() as temporary:
                encoded, reader, env, identity, _, docs, _, _ = self.fixture()
                files = dict(docs['amd64']['files'])
                if key is None:
                    files.pop('evidence/runtime-result.json')
                else:
                    runtime = copy.deepcopy(docs['amd64']['runtime']); runtime[key] = changed
                    files['evidence/runtime-result.json'] = raw(runtime)
                refs = reader.add(identity, 'bad-runtime', files)
                self.write_files(temporary, files)
                with self.assertRaises(ValueError):
                    receipt.seal(encoded, temporary, refs['child-draft.json']['artifact_id'], 'bad-runtime', env, reader)

    def test_assemble_rechecks_each_runtime_result_check_despite_all_true_child(self):
        for key, changed in [('kind', 'rainbond-offline-native-consumer'), ('ready', False), ('platform_deployed', False),
                             *((name, False) for name in receipt.CHECKS)]:
            encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
            runtime = copy.deepcopy(docs['amd64']['runtime']); runtime[key] = changed
            reference = reader.add(identity, 'bad-runtime', {'evidence/runtime-result.json': raw(runtime)})['evidence/runtime-result.json']
            child = copy.deepcopy(docs['amd64']['child'])
            child['evidence_refs'] = [docs['amd64']['refs']['evidence/network.json'], reference]
            parts['amd64'] = reader.add(identity, 'bad-runtime-child', {'child.json': raw(child)})['child.json']
            with self.subTest(key=key), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_assemble_requires_one_exact_runtime_filename_and_kind(self):
        for kind in ('missing', 'wrong-filename', 'duplicate'):
            encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
            child = copy.deepcopy(docs['amd64']['child'])
            network = docs['amd64']['refs']['evidence/network.json']
            if kind == 'missing':
                child['evidence_refs'] = [network]
            elif kind == 'wrong-filename':
                renamed = reader.add(identity, 'renamed-runtime', {'evidence/renamed.json': raw(docs['amd64']['runtime'])})['evidence/renamed.json']
                child['evidence_refs'] = [network, renamed]
            else:
                duplicate = reader.add(identity, 'duplicate-runtime', {'evidence/runtime-result.json': raw(docs['amd64']['runtime'])})['evidence/runtime-result.json']
                child['evidence_refs'].append(duplicate)
            parts['amd64'] = reader.add(identity, 'runtime-shape-child', {'child.json': raw(child)})['child.json']
            with self.subTest(kind=kind), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_runtime_identity_and_original_bytes_cannot_be_replaced(self):
        for key, changed in [('architecture', 'arm64'), ('producer', {'claim': 'current'}),
                             ('candidate_producer', {'claim': 'same'}), ('lock_sha256', 'f' * 64)]:
            encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
            runtime = copy.deepcopy(docs['amd64']['runtime']); runtime[key] = changed
            reference = reader.add(identity, 'identity-runtime', {'evidence/runtime-result.json': raw(runtime)})['evidence/runtime-result.json']
            child = copy.deepcopy(docs['amd64']['child']); child['evidence_refs'] = [reference]
            parts['amd64'] = reader.add(identity, 'identity-child', {'child.json': raw(child)})['child.json']
            with self.subTest(key=key), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)
        encoded, reader, env, _, parts, docs, _, _ = self.fixture()
        reference = docs['amd64']['refs']['evidence/runtime-result.json']
        reader.files[reference['artifact_id'], reference['file']] += b' '
        with self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    def test_entrypoint_manifest_identity_is_required_on_candidate_child_runtime_and_aggregate(self):
        encoded, reader, env, _, parts, _, reference, proof = self.fixture()
        _, _, expected = receipt.load_candidate(encoded, reader)
        self.assertEqual(expected['entrypoints_sha256'], 'e' * 64)
        self.entrypoints_hash.assert_called_with(reference, proof, reader)
        self.assertEqual(receipt.assemble(encoded, parts, env, reader)['entrypoints_sha256'], 'e' * 64)
        for layer in ('child', 'runtime'):
            for changed in (None, 'f' * 64):
                encoded, reader, env, identity, parts, docs, _, _ = self.fixture()
                value = copy.deepcopy(docs['amd64'][layer])
                if changed is None:
                    value.pop('entrypoints_sha256')
                else:
                    value['entrypoints_sha256'] = changed
                child = value if layer == 'child' else copy.deepcopy(docs['amd64']['child'])
                if layer == 'runtime':
                    reference = reader.add(identity, 'entrypoint-runtime', {'evidence/runtime-result.json': raw(value)})['evidence/runtime-result.json']
                    child['evidence_refs'] = [reference]
                parts['amd64'] = reader.add(identity, 'entrypoint-child', {'child.json': raw(child)})['child.json']
                with self.subTest(layer=layer, changed=changed), self.assertRaises(ValueError): receipt.assemble(encoded, parts, env, reader)

    @staticmethod
    def write_files(directory, files):
        for filename, body in files.items():
            path = Path(directory, filename); path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(body)


class EntrypointHashTests(unittest.TestCase):
    def test_hashes_the_materialized_original_bytes_not_reserialized_metadata(self):
        body = b'{ "schema_version": 1, "kind": "rainbond-release-entrypoints", "ready": true, "test_only": false }\n'
        value = json.loads(body)
        materialized = []

        def fetch(reference, proof, reader, output):
            self.assertEqual((reference, proof, reader), ('reference', 'proof', 'reader'))
            target = Path(output) / 'entrypoints.json'; target.write_bytes(body); materialized.append(target)
            return value

        module = types.SimpleNamespace(fetch_from_verified=fetch)
        with patch.dict(sys.modules, {'release_entrypoints': module}):
            measured = receipt._entrypoints_sha256('reference', 'proof', 'reader')
        self.assertEqual(measured, hashlib.sha256(body).hexdigest())
        self.assertNotEqual(measured, hashlib.sha256(raw(value)).hexdigest())
        self.assertFalse(materialized[0].exists())

    def test_missing_helper_missing_original_file_and_metadata_drift_fail_closed(self):
        with patch.dict(sys.modules, {'release_entrypoints': None}), self.assertRaises(ValueError):
            receipt._entrypoints_sha256('reference', 'proof', 'reader')
        with patch.dict(sys.modules, {'release_entrypoints': types.SimpleNamespace(fetch_from_verified=lambda *args: {})}), self.assertRaises((ValueError, OSError)):
            receipt._entrypoints_sha256('reference', 'proof', 'reader')

        def drift(reference, proof, reader, output):
            Path(output, 'entrypoints.json').write_bytes(raw({'kind': 'rainbond-release-entrypoints', 'ready': False}))
            return {'kind': 'rainbond-release-entrypoints', 'ready': True}

        with patch.dict(sys.modules, {'release_entrypoints': types.SimpleNamespace(fetch_from_verified=drift)}), self.assertRaises(ValueError):
            receipt._entrypoints_sha256('reference', 'proof', 'reader')

if __name__ == '__main__':
    unittest.main()
