import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import install_smoke as smoke


# capability_id: rainbond.release.standalone-install-evidence
class InstallSmokeTests(unittest.TestCase):
    def fixture(self):
        index = json.dumps({'schemaVersion': 2, 'manifests': [
            {'digest': 'sha256:' + digit * 64, 'platform': {'os': 'linux', 'architecture': arch}}
            for digit, arch in [('1', 'amd64'), ('2', 'arm64')]]}).encode()
        pods = {'items': [self.pod('rbd-api', 'rbd-api'), self.pod('rbd-app-ui', 'rainbond'), self.pod('rbd-mq', 'rbd-mq')]}
        env = {'VERSION': 'v6.13.0-release', 'ARCH': 'amd64', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
               'GITHUB_RUN_ID': '10', 'GITHUB_RUN_ATTEMPT': '2', 'GITHUB_SHA': 'a' * 40,
               'GITHUB_WORKFLOW_SHA': 'a' * 40,
               'CHART_SHA': 'b' * 40, 'CONSOLE_SHA': 'c' * 40}
        return index, pods, env

    def installer_evidence(self,environment):
        identity={'schema_version':1,'kind':'rainbond-installer-identity','version':environment['VERSION'],
            'producer':{'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
                'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'source_sha':environment['GITHUB_WORKFLOW_SHA'],
                'workflow_path':'.github/workflows/release.yml'},
            'entrypoints_sha256':'a'*64,'install_script_sha256':'b'*64}
        actual=smoke.installer_execution('sha256:'+'c'*64,'sha256:'+'c'*64,identity)
        return identity,actual

    def pod(self, role, image):
        return {'metadata': {'uid': role + '-uid', 'name': role + '-pod', 'labels': {'name': role}},
                'spec': {'containers': [{'name': role, 'image': 'rainbond/' + image + ':v6.13.0-release-esgz',
                                        'env': [{'name': 'DB_PASSWORD', 'value': 'must-not-save'}]}]},
                'status': {'phase': 'Running', 'conditions': [{'type': 'Ready', 'status': 'True'}],
                           'containerStatuses': [{'name': role, 'ready': True,
                                                  'imageID': 'containerd://sha256:' + '3' * 64}]}}

    def test_both_native_platforms_and_index_bytes_are_bound(self):
        index, _, _ = self.fixture()
        image = smoke.image_identity(index, 'amd64', 'v6.13.0-release')
        self.assertEqual(image['index_digest'], 'sha256:' + hashlib.sha256(index).hexdigest())
        self.assertEqual(image['native_digest'], 'sha256:' + '1' * 64)
        self.assertTrue(image['reference'].endswith('@sha256:' + '1' * 64))
        for arch in ['s390x', 'arm']:
            with self.subTest(arch=arch), self.assertRaises(ValueError):
                smoke.image_identity(index, arch, 'v6.13.0-release')
        value = json.loads(index)
        for manifests in [value['manifests'][:1], value['manifests'] + value['manifests'][:1]]:
            with self.assertRaises(ValueError):
                smoke.image_identity(json.dumps(dict(value, manifests=manifests)).encode(), 'amd64', 'v6.13.0-release')

    def test_running_container_alone_or_unready_missing_workload_cannot_pass(self):
        _, pods, _ = self.fixture()
        self.assertEqual(set(smoke.installed_pods(pods, 'v6.13.0-release')), {'rbd-api', 'rbd-app-ui', 'rbd-mq'})
        bad = [dict(items=[]), dict(items=pods['items'][:1])]
        for field, value in [('phase', 'Pending'), ('conditions', []), ('containerStatuses', [])]:
            changed = copy.deepcopy(pods)
            changed['items'][0]['status'][field] = value
            bad.append(changed)
        changed = copy.deepcopy(pods)
        changed['items'][0]['status']['containerStatuses'][0]['imageID'] = ''
        bad.append(changed)
        changed = copy.deepcopy(pods)
        changed['items'][0]['spec']['containers'][0]['image'] = 'rainbond/rbd-api:v6.12.0-release'
        bad.append(changed)
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                smoke.installed_pods(value, 'v6.13.0-release')

    def test_fresh_install_requires_new_ready_mq_instead_of_a_retained_old_instance(self):
        _,pods,_=self.fixture()
        without_mq={'items':[pod for pod in pods['items']if pod['metadata']['labels']['name']!='rbd-mq']}
        with self.subTest(failure='missing-mq'),self.assertRaises(ValueError):
            smoke.installed_pods(without_mq,'v6.13.0-release')
        for failure in ('old-version','missing-uid','not-ready','missing-image-id'):
            candidate=copy.deepcopy(without_mq);mq=self.pod('rbd-mq','rbd-mq')
            if failure=='old-version':mq['spec']['containers'][0]['image']='rainbond/rbd-mq:v6.12.0-release'
            if failure=='missing-uid':mq['metadata']['uid']=''
            if failure=='not-ready':mq['status']['containerStatuses'][0]['ready']=False
            if failure=='missing-image-id':mq['status']['containerStatuses'][0]['imageID']=''
            candidate['items'].append(mq)
            with self.subTest(failure=failure),self.assertRaises(ValueError):
                smoke.installed_pods(candidate,'v6.13.0-release')

    def test_safe_pod_projection_never_retains_environment_or_secret_payload(self):
        _, pods, _ = self.fixture()
        projected = smoke.safe_pods(pods)
        self.assertNotIn('DB_PASSWORD', json.dumps(projected))
        self.assertNotIn('must-not-save', json.dumps(projected))
        self.assertEqual(projected['items'][0]['status']['containerStatuses'][0]['imageID'],
                         pods['items'][0]['status']['containerStatuses'][0]['imageID'])

    def test_receipt_requires_actual_console_version_api_readiness_and_candidate_pods(self):
        index, pods, env = self.fixture()
        console = {'data': {'bean': {'version': {'value': env['VERSION'] + '-abcdef1234-20261209'}}}}
        config = {'Architecture': 'amd64', 'Os': 'linux', 'Config': {'Labels': {
            'org.opencontainers.image.revision': env['CONSOLE_SHA'], 'io.rainbond.chart.revision': env['CHART_SHA']}}}
        identity,execution=self.installer_evidence(env)
        receipt = smoke.receipt(index, pods, console, b'ok\n', env, config,identity,execution)
        self.assertTrue(receipt['installer_executed'])
        self.assertEqual(receipt['entrypoints_sha256'],identity['entrypoints_sha256'])
        with self.assertRaises(ValueError):smoke.receipt(index,pods,console,b'ok',env,config)
        with self.assertRaises(ValueError):smoke.receipt(index,pods,console,b'ok',env,config,identity,dict(execution,installer_executed=False))
        self.assertTrue(receipt['platform_deployed'])
        self.assertFalse(receipt['test_only'])
        self.assertEqual(receipt['producer']['attempt'], 2)
        self.assertEqual(receipt['standalone_chart_sha'], env['CHART_SHA'])
        self.assertTrue(receipt['api_reachable'])
        for label in ['org.opencontainers.image.revision', 'io.rainbond.chart.revision']:
            changed = copy.deepcopy(config)
            changed['Config']['Labels'][label] = 'd' * 40
            with self.assertRaises(ValueError):
                smoke.receipt(index, pods, console, b'ok', env, changed,identity,execution)
        for wrong_version in ['v6.12.0-release', 'v6.13.0-releaseevil', '']:
            value = copy.deepcopy(console)
            value['data']['bean']['version']['value'] = wrong_version
            with self.assertRaises(ValueError):
                smoke.receipt(index, pods, value, b'ok', env, config,identity,execution)
        for response in [b'', b'not ready', b'{"status":"failed"}']:
            with self.assertRaises(ValueError):
                smoke.receipt(index, pods, console, response, env, config,identity,execution)

    # Reproduce a hosted runner whose workflow SHA differs from our fixture.
    @patch.dict(os.environ, {'GITHUB_REPOSITORY':'fixture/host-ci','GITHUB_RUN_ID':'999',
        'GITHUB_RUN_ATTEMPT':'9','GITHUB_SHA':'e'*40,'GITHUB_WORKFLOW_SHA':'f'*40})
    def test_cli_preserves_original_index_and_produces_validated_receipt(self):
        index, pods, env = self.fixture()
        root_script = str(Path(smoke.__file__).resolve())
        console = {'data': {'bean': {'version': {'value': env['VERSION']}}}}
        config = {'Architecture': 'amd64', 'Os': 'linux', 'Config': {'Labels': {
            'org.opencontainers.image.revision': env['CONSOLE_SHA'], 'io.rainbond.chart.revision': env['CHART_SHA']}}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'standalone-index.json').write_bytes(index)
            identity,execution=self.installer_evidence(env)
            for name, value in [('pods.json', pods), ('console-info.json', console), ('image-config.json', config),
                                ('installer-identity.json',identity),('installer-execution.json',execution)]:
                (root / name).write_text(json.dumps(value))
            (root / 'api-ready.txt').write_bytes(b'ok')
            runtime = {key: value for key, value in os.environ.items() if key in (
                'PATH', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TMPDIR', 'TMP', 'TEMP',
                'LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH', 'SYSTEMROOT')}
            def run(command, **kwargs):
                return subprocess.run([sys.executable, root_script, command, '--directory', directory],
                                      env={**runtime, **env}, text=True, capture_output=True, **kwargs)
            self.assertEqual(run('image', check=True).stdout.strip(), smoke.image_identity(index, 'amd64', env['VERSION'])['reference'])
            self.assertNotIn('must-not-save', run('pods', input=json.dumps(pods), check=True).stdout)
            run('receipt', check=True)
            value = json.loads((root / 'install-smoke.json').read_bytes())
            self.assertEqual(value['architecture'], 'amd64')
            self.assertTrue(value['actual_install_executed'])
            self.assertEqual(set(value['pods']),{'rbd-api','rbd-app-ui','rbd-mq'})
            self.assertEqual(value['pods']['rbd-mq'][0]['metadata']['uid'],'rbd-mq-uid')
            self.assertEqual(value['producer'],{key:value for key,value in identity['producer'].items()if key!='workflow_path'})
            self.assertEqual((root / 'standalone-index.json').read_bytes(), index)
            (root / 'api-ready.txt').write_bytes(b'not ready')
            failed = run('receipt')
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn('API readiness endpoint did not pass', failed.stderr)
            source = root / 'Dockerfile'
            source.write_text('RUN git clone --depth=1 -b V6-k3s https://github.com/goodrain/rainbond-chart.git')
            pinned = subprocess.run([sys.executable, root_script, 'pin-chart', '--dockerfile', str(source),
                                     '--chart-sha', env['CHART_SHA']], capture_output=True, text=True, check=True)
            self.assertIn(env['CHART_SHA'], pinned.stdout)
            self.assertNotIn(env['CHART_SHA'], source.read_text())

    def test_public_installer_bundle_is_bound_to_original_producer_and_every_file(self):
        from dev_build_proof import canonical
        from release_entrypoints_test import ReleaseEntrypointTests
        _,proof,reference,files,manifest=ReleaseEntrypointTests().fixture()
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory)
            for name,raw in files.items():(root/name).write_bytes(raw)
            (root/'entrypoints.json').write_bytes(canonical(manifest))
            identity=smoke.validate_installer_bundle(root,reference,proof)
            self.assertEqual(identity['entrypoints_sha256'],hashlib.sha256(canonical(manifest)).hexdigest())
            self.assertEqual(identity['install_script_sha256'],hashlib.sha256(files['install.sh']).hexdigest())
            (root/'install.sh').write_bytes(b'changed installer')
            with self.assertRaises(ValueError):smoke.validate_installer_bundle(root,reference,proof)

    def test_installer_execution_requires_the_running_container_to_use_the_pre_pulled_native_image(self):
        identity={'entrypoints_sha256':'a'*64,'install_script_sha256':'b'*64}
        expected='sha256:'+'c'*64
        value=smoke.installer_execution(expected,expected,identity)
        self.assertTrue(value['installer_executed'])
        self.assertEqual(value['entrypoints_sha256'],identity['entrypoints_sha256'])
        for actual in ['sha256:'+'d'*64,'',expected+' drift']:
            with self.subTest(actual=actual),self.assertRaises(ValueError):smoke.installer_execution(expected,actual,identity)

    def test_installer_cli_reads_actual_pending_producer_and_records_only_matching_running_image(self):
        from dev_build_proof import canonical
        from release_build_proof import encode
        import release_entrypoints
        import esgz_proof
        from upgrade_release_gate_test import UpgradeGateTests
        from unittest.mock import patch
        with tempfile.TemporaryDirectory()as directory:
            root=Path(directory)
            proof,_,identity,reference,env,store,_=UpgradeGateTests().producer_fixture(root/'producer')
            proof['source_origins']['rainbond-chart']={'kind':'git','repository':'https://github.com/goodrain/rainbond-chart','commit':'e'*40}
            raw=canonical(proof)
            ref=store.add('release-producer-receipt-1',{'release-provenance.json':raw},run=identity['run_id'])['release-provenance.json']
            reference.update(artifact_id=ref['artifact_id'],artifact_name=ref['name'],file_name=ref['file'],file_sha256=ref['sha256'],size=ref['size'])
            reference['offline_inputs']['platform']['provenance']=ref
            files={'install.sh':b'fixture installer','upgrade-versions.json':b'[]','chart.patch':b'', 'rainbond-6.13.0.tgz':b'fixture chart'}
            manifest=release_entrypoints.manifest(reference,proof,files,'f'*64,'2026-12-09T12:00:00Z')
            bundle=root/'bundle';bundle.mkdir();evidence=root/'evidence';evidence.mkdir()
            for name,body in files.items():(bundle/name).write_bytes(body)
            (bundle/'entrypoints.json').write_bytes(canonical(manifest))
            environment={**env,'GITHUB_WORKFLOW_SHA':identity['source_sha'],'PRODUCER_REF_AP':encode(reference),'VERSION':proof['tag']}
            with patch.dict(os.environ,environment),patch.object(esgz_proof.offline_inputs,'Resolver',return_value=store.reader),\
                 patch.object(sys,'argv',['install_smoke.py','installer','--directory',str(evidence),'--bundle',str(bundle)]):smoke.main()
            value=json.loads((evidence/'installer-identity.json').read_bytes())
            self.assertEqual(value['entrypoints_sha256'],hashlib.sha256(canonical(manifest)).hexdigest())
            for name in ['native-image-id.txt','container-image-id.txt']:(evidence/name).write_text('sha256:'+'c'*64+'\n')
            with patch.object(sys,'argv',['install_smoke.py','installed-image','--directory',str(evidence)]):smoke.main()
            execution=json.loads((evidence/'installer-execution.json').read_bytes())
            self.assertTrue(execution['installer_executed'])
            (evidence/'container-image-id.txt').write_text('sha256:'+'d'*64)
            with patch.object(sys,'argv',['install_smoke.py','installed-image','--directory',str(evidence)]),self.assertRaises(ValueError):smoke.main()

    def test_chart_clone_uses_exact_commit_and_unexpected_source_fails_closed(self):
        original = 'RUN apk add --no-cache wget && \\\n    git clone --depth=1 -b V6-k3s https://github.com/goodrain/rainbond-chart.git && \\\n    helm package rainbond-chart\n'
        actual = smoke.pin_chart(original, 'f' * 40)
        self.assertIn('git -C rainbond-chart fetch --depth=1 origin ' + 'f' * 40, actual)
        self.assertIn('git -C rainbond-chart checkout --detach FETCH_HEAD', actual)
        self.assertNotIn('git clone', actual)
        for sha in ['main', 'f' * 39, 'f' * 40 + ';false']:
            with self.assertRaises(ValueError):
                smoke.pin_chart(original, sha)
        with self.assertRaises(ValueError):
            smoke.pin_chart(original + original, 'f' * 40)
        with self.assertRaises(ValueError):
            smoke.pin_chart(original.replace('V6-k3s', 'new-branch'), 'f' * 40)


if __name__ == '__main__':
    unittest.main()
