"""Raw-only transport contract using transaction stubs, never a TOS or SDK run."""
import ast
import base64
from contextlib import ExitStack, redirect_stdout
import copy
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

import artifact_handoff
import artifact_receive
import namespace
import relay
import relay_server
import release
import server_archive
import server_resources
from inventory_test import artifact, manifest
from relay_loader_test import registered_preparers

HERE = Path(__file__).resolve().parent


class Response(io.BytesIO):
    status = 200
    def __init__(self, raw):
        super().__init__(raw)
        self.headers = {'Content-Length': str(len(raw))}


class ResourceRoutingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.context = dict(release='v0.0.1-release', snapshot='1'*16,
                            run_id='123456789', attempt=1, source='a'*40)
        self.body = b'public raw upstream fixture'
        original = artifact('tool/v1.tgz', self.body)
        original['architectures'] = ['amd64','arm64']
        self.value = manifest(original)
        self.value.update(release=self.context['release'], snapshot=self.context['snapshot'],
                          dependency_mirror='https://public.example.com/cnb/releases/'+'1'*16+'/dependencies')
        self.raw = namespace.canonical(self.value)
        self.sha = hashlib.sha256(self.raw).hexdigest()
        self.shared, self.cache, self.task = namespace.paths(self.context, self.home)
        (self.cache / 'blobs/sha256' / self.sha).write_bytes(self.raw)
        self.pin = '2'*64
        self.gate = dict(client_sha256=self.pin, memfd_config_read_accepted=True, stat_succeeded=True)
        self.part = dict(schema_version=1, base_manifest_sha256=self.sha, kind='resources', architecture='amd64',
                         artifacts=copy.deepcopy(self.value['artifacts']), resource_checks=[
                             dict(path='tool/v1.tgz', sha256=hashlib.sha256(self.body).hexdigest(),
                                  bytes=len(self.body), url=self.value['dependency_mirror']+'/tool/v1.tgz', reused=True)])

    def assert_lease(self):
        server_archive._held_lock(self.shared)
        with (self.shared/'.cnb-pack.lock').open('rb') as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def initial(self, architecture='amd64'):
        return dict(context=self.context, manifest_sha256=self.sha, kind='resources', architecture=architecture,
                    mirrors=[], tos_prefix='tos://public-test/cnb', client_sha256=self.pin,
                    verified_memfd_client_sha256=self.pin, previous_manifest_sha256=None,
                    previous_lock_sha256=None, image_metadata=[], crane_sha256=None, blob_sources={})

    def server_case(self, architecture='amd64', reuse=True, previous=False, fail_gate=False, fail_reserve=False):
        initial = self.initial(architecture)
        part = dict(self.part, architecture=architecture)
        seen = []
        case = self
        class Resources:
            def __init__(tx, raw, arch, context, **kwargs):
                case.assertEqual((raw, arch, context), (case.raw, architecture, case.context))
                tx.manifest = case.value
                tx.plan_value = None
                tx.scope = namespace.directory(case.task/('resources-'+arch), case.shared)
                seen.append(('construct', kwargs))
            def plan(tx, known_artifacts=None):
                case.assert_lease()
                seen.append(('plan', known_artifacts))
                tx.plan_value = {'resources': [dict(disposition='reuse' if reuse else 'missing')]}
                return tx.plan_value
            def preflight(tx, receipt):
                case.assert_lease()
                seen.append(('reserve', receipt))
                if fail_reserve:
                    raise ValueError('fixed resource preflight failure')
                return dict(reservation_id='3'*64, files={})
            def complete(tx, profile):
                case.assert_lease()
                case.assertEqual(profile['verified_memfd_client_sha256'], case.pin)
                seen.append(('complete', None))
                return part
            def close(tx):
                seen.append(('close', None))
        receipt = dict(complete=True, current_manifest_sha256=self.sha, resources=[])
        config = b'public-fixture-config\n'
        private = dict(tos_config_b64=base64.b64encode(config).decode(),
                       tos_config_sha256=hashlib.sha256(config).hexdigest())
        commands = [dict(operation='plan'), dict(operation='client-gate', **private),
                    dict(operation='reserve', receipt=receipt), dict(operation='complete', **private), dict(operation='quit')]
        output = io.BytesIO()
        with ExitStack() as stack:
            stack.enter_context(patch.object(relay_server.server_driver, 'Resources', Resources, create=True))
            offline = stack.enter_context(patch.object(relay_server.server_driver, 'Dependencies', side_effect=AssertionError('SDK transaction used')))
            images = stack.enter_context(patch.object(relay_server.server_images, 'Images', side_effect=AssertionError('image transaction used')))
            metadata = stack.enter_context(patch.object(relay_server.server_metadata, 'Metadata', side_effect=AssertionError('Ready transaction used')))
            stack.enter_context(patch.object(relay_server.client_config, 'exact_client', return_value=64))
            gate = stack.enter_context(patch.object(relay_server.client_config, 'verify_readonly',
                                                   side_effect=[self.gate, dict(self.gate, stat_succeeded=False)] if fail_gate else None,
                                                   return_value=self.gate))
            anchor = stack.enter_context(patch.object(relay_server.client_config, 'verify_anchor', return_value=self.gate))
            if previous:
                initial.update(previous_manifest_sha256='4'*64, previous_lock_sha256='5'*64)
                prior_manifest = b'public prior manifest'; prior_lock = b'public prior lock'
                initial['previous_manifest_sha256'] = hashlib.sha256(prior_manifest).hexdigest()
                initial['previous_lock_sha256'] = hashlib.sha256(prior_lock).hexdigest()
                (self.cache/'blobs/sha256'/initial['previous_manifest_sha256']).write_bytes(prior_manifest)
                (self.cache/'blobs/sha256'/initial['previous_lock_sha256']).write_bytes(prior_lock)
                prior = dict(manifest=self.value, artifacts=self.value['artifacts'], dependency_mirror=self.value['dependency_mirror'],
                             packages=[dict(kind='images', architecture='all', url='https://public.example.com/cnb/prior-image')])
                stack.enter_context(patch.object(relay_server.previous_ready, 'validate', return_value=prior))
            code = relay_server.serve(initial, io.BytesIO(b''.join(namespace.canonical(c)+b'\n' for c in commands)), output, home=self.home)
            offline.assert_not_called(); images.assert_not_called(); metadata.assert_not_called()
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        return code, rows, seen, gate, anchor, part

    def test_server_resources_uses_raw_transaction_and_same_readonly_gate_under_lease(self):
        for architecture in ('amd64', 'arm64'):
            with self.subTest(architecture=architecture):
                code, rows, seen, gate, anchor, part = self.server_case(architecture)
                self.assertEqual(code, 0)
                self.assertEqual(rows[0]['kind'], 'resources')
                self.assertEqual(next(row['value'] for row in rows if row.get('operation')=='complete'), part)
                self.assertEqual([name for name, _ in seen], ['construct','plan','reserve','complete','close'])
                self.assertEqual(gate.call_count, 2); anchor.assert_not_called()
                self.assertNotIn('packages', part)

    def test_all_missing_resources_preserve_previous_anchor_and_known_artifacts(self):
        code, rows, seen, gate, anchor, _ = self.server_case(reuse=False, previous=True)
        self.assertEqual(code, 0); gate.assert_not_called(); self.assertEqual(anchor.call_count, 2)
        self.assertEqual(anchor.call_args.args[1:],('https://public.example.com/cnb','https://public.example.com/cnb/prior-image'))
        self.assertEqual(seen[1], ('plan', self.value['artifacts']))
        self.assertEqual(seen[0][1]['previous_source']['artifacts'], self.value['artifacts'])
        self.assertIn(self.value['dependency_mirror'], seen[0][1]['mirrors'])

    def test_failed_gate_or_reservation_never_calls_raw_complete(self):
        for failure in ('gate', 'reserve'):
            with self.subTest(failure=failure):
                code, rows, seen, _, _, _ = self.server_case(fail_gate=failure=='gate', fail_reserve=failure=='reserve')
                self.assertEqual(code, 2)
                self.assertEqual(rows[-1]['phase'], 'complete' if failure=='gate' else 'reserve')
                self.assertNotIn('complete', [name for name, _ in seen]); self.assertEqual(seen[-1][0], 'close')

    def test_missing_resources_implementation_and_all_architecture_never_fall_back_to_sdk(self):
        for architecture in ('amd64', 'all'):
            with self.subTest(architecture=architecture), patch.object(relay_server.server_driver, 'Resources', None, create=True), patch.object(relay_server.server_driver, 'Dependencies') as offline:
                output = io.BytesIO()
                self.assertEqual(relay_server.serve(self.initial(architecture), io.BytesIO(), output, home=self.home), 2)
                offline.assert_not_called()
                self.assertEqual(json.loads(output.getvalue().splitlines()[-1])['type'], 'error')

    def runner_case(self, architecture='amd64', reuse=False, fail_handoff=False):
        with registered_preparers():return self._runner_case(architecture,reuse,fail_handoff)

    def _runner_case(self, architecture='amd64', reuse=False, fail_handoff=False):
        self.value['artifacts'][0]['architectures'] = [architecture]
        header=bytearray(64);header[:6]=b'\x7fELF\x02\x01';header[18:20]=(62).to_bytes(2,'little')
        public_client=self.root/'public-client';public_client.write_bytes(header);self.pin=namespace.sha(public_client);self.gate['client_sha256']=self.pin
        lock = self.root/'lock.json'; lock.write_bytes(namespace.canonical(dict(preparer_sha256=release.preparer_hashes())))
        value = dict(self.value, lock_sha256=namespace.sha(lock))
        raw = namespace.canonical(value); digest = hashlib.sha256(raw).hexdigest()
        path = self.root/'runner-manifest'; path.write_bytes(raw)
        def mirror(request, **kwargs):
            if reuse: return Response(self.body)
            raise HTTPError(request.full_url, 404, 'public fixture missing', {}, None)
        plan = server_resources.plan(raw, architecture, opener=mirror)
        work = self.root/('runner-'+architecture+('-reuse' if reuse else 'missing'))
        args = SimpleNamespace(kind='resources', architecture=architecture, manifest=path, lock=lock,
                               work_dir=work, output=self.root/('part-'+work.name), mirrors=[], tos_prefix='tos://public-test/cnb',
                               previous_manifest=self.root/'absent', previous_lock=self.root/'absent-lock', tosutil=None)
        case = self; calls = []; budget = {}
        class Session:
            def __init__(session, source, codes, env, initial, **kwargs):
                case.assertEqual(initial['kind'], 'resources')
            def __enter__(session):
                session.lease=server_archive.pack_lock(case.shared, timeout_seconds=0); session.lease.__enter__()
                return session
            def __exit__(session, *error):
                session.lease.__exit__(None,None,None)
                return False
            def request(session, operation, **kwargs):
                case.assert_lease(); calls.append(operation)
                if operation=='client-info': return dict(schema_version=1,state='pinned_client_present',sha256=case.pin,bytes=64,elf_amd64=True)
                if operation=='plan': return plan
                if operation=='client-gate': return case.gate
                if operation=='reserve':
                    receipt=kwargs['receipt'];case.assertEqual(receipt['current_manifest_sha256'],digest)
                    case.assertEqual(receipt['resources'][0]['artifact'],value['artifacts'][0]) if not reuse else case.assertEqual(receipt['resources'],[])
                    budget.update(reservation_id='3'*64, files={row['sha256']:row['size'] for row in receipt['transfer_manifest']['files']})
                    return budget
                if operation=='complete': return dict(case.part, architecture=architecture, base_manifest_sha256=digest)
                raise AssertionError(operation)
        real_fetch = relay.raw_fetch.fetch_server_missing
        upstream_calls = []
        def upstream(request, **kwargs): upstream_calls.append(request.full_url); return Response(self.body)
        def fetch(*args, **kwargs): return real_fetch(*args, **kwargs, opener=upstream, reserve_bytes=0)
        def handoff(**kwargs):
            case.assert_lease();calls.append('handoff')
            case.assertEqual(kwargs['provenance_sha256'],namespace.sha(work/'raw-plan.json'))
            case.assertEqual(kwargs['manifest_sha256'],digest)
            case.assertEqual(kwargs['budget'],budget)
            original=json.loads(Path(kwargs['plan_path']).read_bytes())
            for row in original['files']:
                case.assertEqual((kwargs['data_root']/row['path']).read_bytes(),case.body)
            if fail_handoff: raise artifact_receive.Failure('file_sha256')
            return dict(verified=True,plan_sha256=kwargs['plan_sha'],files=original['files'])
        with redirect_stdout(io.StringIO()), patch.object(relay.relay_transport,'Session',Session), patch.object(relay,'tool',return_value=(self.root/'public-client',self.pin,64)), \
             patch.object(relay,'opaque_config',side_effect=lambda *a:bytearray(b'public fixture config')), \
             patch.object(relay.ssh_transfer,'transfer') as ssh, patch.object(relay.raw_fetch,'fetch_server_missing',side_effect=fetch), \
             patch.object(relay.registry_metadata,'download_missing',side_effect=AssertionError('OCI path used')):
            if fail_handoff:
                with self.assertRaises(artifact_receive.Failure): relay.package(args,dict(GITHUB_RUN_ID=self.context['run_id'],GITHUB_RUN_ATTEMPT='1',GITHUB_SHA=self.context['source'],TOSUTIL_SHA256=self.pin,TOSUTIL_URL='https://public.tos.volces.com/tosutil'),handoff=handoff)
                part=None
            else:
                part=relay.package(args,dict(GITHUB_RUN_ID=self.context['run_id'],GITHUB_RUN_ATTEMPT='1',GITHUB_SHA=self.context['source'],TOSUTIL_SHA256=self.pin,TOSUTIL_URL='https://public.tos.volces.com/tosutil'),handoff=handoff)
                case.assertEqual(json.loads(args.output.read_bytes()),part)
            case.assertEqual(ssh.call_count,1,'only the small fixed-code bootstrap uses direct SSH')
        return calls, upstream_calls, part

    def test_runner_resources_fetches_only_missing_and_hands_off_inside_lease_for_both_arches(self):
        for architecture in ('amd64','arm64'):
            with self.subTest(architecture=architecture):
                calls, upstream, part=self.runner_case(architecture)
                self.assertEqual(calls,['client-info','plan','client-gate','reserve','handoff','complete'])
                self.assertEqual(upstream,[self.value['artifacts'][0]['uri']])
                self.assertEqual((part['kind'],part['architecture']),('resources',architecture))

    def test_runner_existing_resources_skip_download_and_handoff_but_return_resources_part(self):
        calls,upstream,part=self.runner_case(reuse=True)
        self.assertEqual(calls,['client-info','plan','client-gate','reserve','complete']);self.assertEqual(upstream,[])
        self.assertEqual(part['kind'],'resources')

    def test_handoff_failure_aborts_before_server_publication(self):
        calls,_,part=self.runner_case(fail_handoff=True)
        self.assertNotIn('complete',calls);self.assertIsNone(part)

    def test_resources_without_explicit_artifact_transport_rejects_before_ssh(self):
        args=SimpleNamespace(kind='resources',architecture='amd64',manifest=self.root/'absent')
        with patch.object(relay.ssh_transfer,'transfer') as ssh, self.assertRaises(ValueError):
            relay._package(args,{},None)
        ssh.assert_not_called()

    def test_receivers_and_owned_server_helpers_use_python38_syntax_and_api_subset(self):
        unavailable={'removeprefix','removesuffix','is_relative_to','file_digest','cancel_futures','to_thread','zoneinfo'}
        for name in (*artifact_handoff.MODULES,'client_config','relay_server'):
            raw=(HERE/(name+'.py')).read_text();tree=ast.parse(raw,feature_version=(3,8))
            self.assertFalse({node.attr for node in ast.walk(tree) if isinstance(node,ast.Attribute)} & unavailable,name)
        pins={name+'.py':namespace.sha(HERE/(name+'.py')) for name in artifact_handoff.MODULES}
        ast.parse(artifact_handoff.bootstrap(HERE,pins),feature_version=(3,8))

if __name__=='__main__':unittest.main()
