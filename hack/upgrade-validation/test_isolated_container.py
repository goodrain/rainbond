"""Boundary and lifecycle tests; no installation container or release is run."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import os
import io
import struct
import tarfile
import types
import sys
import tempfile
import unittest
from unittest.mock import patch

import isolated_container as driver


class ContainerBoundaryTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(driver.Path, 'home', return_value=Path('/nonexistent/acceptance-home'))
        patcher.start(); self.addCleanup(patcher.stop)

    def environment(self, root):
        return {'RUNNER_ENVIRONMENT': 'github-hosted', 'GITHUB_REPOSITORY': 'goodrain/rainbond',
                'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_REF': 'refs/heads/main',
                'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_SHA': 'a'*40, 'GITHUB_WORKFLOW_SHA': 'a'*40,
                'GITHUB_WORKFLOW_REF': 'goodrain/rainbond/.github/workflows/release-613-acceptance.yml@refs/heads/main',
                'RUNNER_TEMP': str(root)}

    # capability_id: rainbond.upgrade-validation.container-isolation-boundaries
    def test_only_official_native_host_and_same_native_docker_architecture_are_permitted(self):
        env = self.environment(Path('/runner/temp'))
        driver.validate_outer(env, 'arm64', 'a'*40, system='Linux', machine='aarch64')
        for changes in ({'RUNNER_ENVIRONMENT': 'self-hosted'}, {'GITHUB_REPOSITORY': 'other/project'},
                        {'GITHUB_REF': 'refs/heads/dev'}, {'GITHUB_EVENT_NAME': 'push'}, {'GITHUB_SHA': 'b'*40},
                        {'KUBECONFIG': '/customer/cluster.yaml'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                driver.validate_outer({**env, **changes}, 'arm64', 'a'*40, system='Linux', machine='aarch64')
        for system, machine in [('Darwin', 'arm64'), ('Linux', 'x86_64')]:
            with self.assertRaises(ValueError): driver.validate_outer(env, 'arm64', 'a'*40, system=system, machine=machine)
        driver.validate_server({'OSType': 'linux', 'Architecture': 'aarch64'}, 'arm64')
        with self.assertRaises(ValueError): driver.validate_server({'OSType': 'linux', 'Architecture': 'x86_64'}, 'arm64')
        driver.validate_server({'Os': 'linux', 'Architecture': 'arm64'}, 'arm64')

    def test_remote_docker_and_credential_bearing_endpoints_are_rejected_without_connecting(self):
        for endpoint in ('ssh://customer', 'tcp://192.0.2.3:2375', 'tcp://user:$PASSWORD@127.0.0.1:2375'):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError): driver.local_endpoint({'DOCKER_HOST': endpoint})
        self.assertEqual(driver.local_endpoint({'DOCKER_HOST': 'unix:///var/run/docker.sock'}), 'unix:///var/run/docker.sock')
        with patch.object(driver, 'run_command', return_value=json.dumps([{'Endpoints': {'docker': {'Host': 'ssh://customer'}}}])):
            with self.assertRaises(ValueError): driver.local_endpoint({'DOCKER_CONTEXT': 'remote'})

    def test_child_environment_does_not_inherit_credentials_proxies_git_headers_or_home(self):
        env = {**self.environment(Path('/runner/temp')), 'GH_TOKEN': '$GH_TOKEN', 'GITHUB_TOKEN': '$GITHUB_TOKEN',
               'E2E_READ_TOKEN': '$E2E_READ_TOKEN', 'CROSS_REPO_RELEASE_TOKEN': '$CROSS_REPO_RELEASE_TOKEN',
               'HTTP_PROXY': '$HTTP_PROXY', 'GIT_CONFIG_VALUE_0': '$GIT_HEADER', 'HOME': '/outer/home',
               'DOCKER_HOST': 'ssh://customer'}
        child = driver.child_environment(env, '/node/bin')
        self.assertEqual(child['HOME'], '/root')
        self.assertEqual(child['GITHUB_RUN_ID'], '123')
        for key in ('GH_TOKEN', 'GITHUB_TOKEN', 'E2E_READ_TOKEN', 'CROSS_REPO_RELEASE_TOKEN',
                    'HTTP_PROXY', 'GIT_CONFIG_VALUE_0', 'DOCKER_HOST'):
            self.assertNotIn(key, child)
        self.assertNotIn('/outer/home', json.dumps(child))
        driver._no_credentials({'decoded':{'docker_embedded_dns_proxy_blocked':True}})
        for value in ({'HTTP_PROXY':False},{'docker_embedded_dns_proxy_blocked':'$PRIVATE_PROXY'},{'token':True}):
            with self.assertRaises(ValueError):driver._no_credentials(value)

    def test_tool_lock_must_be_official_exact_two_architectures_and_pin_each_package(self):
        lock = self.lock()
        driver.validate_tool_lock(lock, lock['base_image'], 'arm64')
        for mutate in (lambda value: value.update(base_image='ubuntu:latest'),
                       lambda value: value.update(snapshot='latest'),
                       lambda value: value['architectures'].pop('arm64'),
                       lambda value: value['architectures']['arm64']['packages'].update(sudo='$(arbitrary-command)'),
                       lambda value: value['architectures']['arm64']['helm'].update(url='https://customer.invalid/tool.tar.gz')):
            changed = copy.deepcopy(lock); mutate(changed)
            with self.assertRaises(ValueError): driver.validate_tool_lock(changed, lock['base_image'], 'arm64')

    def lock(self):
        return {'schema_version': 1, 'kind': 'rainbond-isolated-native-tool-lock', 'suite': 'noble',
                'base_image': 'docker.io/library/ubuntu:24.04@sha256:'+'b'*64, 'snapshot': '20261209T000000Z',
                'architectures': {arch: {'packages': {name: '1.0-1' for name in driver.REQUIRED_PACKAGES},
                    'helm': {'version': 'v3.18.0', 'url': 'https://get.helm.sh/helm-v3.18.0-linux-'+arch+'.tar.gz',
                             'sha256': 'c'*64}} for arch in ('amd64', 'arm64')}}

    def test_git_worktree_and_persisted_checkout_credentials_cannot_be_mounted(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory).resolve()/'source'; source.mkdir()
            (source/'.git').write_text('gitdir: /outside/worktree')
            with self.assertRaises(ValueError): driver.validate_source(source, 'a'*40)
            (source/'.git').unlink(); (source/'.git').mkdir()
            (source/'.git/config').write_text('[http "https://github.com/"]\nextraheader = $GIT_HEADER\n')
            with self.assertRaises(ValueError): driver.validate_source(source, 'a'*40)
            (source/'.git/config').write_text('[http "https://$USER:$CHECKOUT_PASSWORD@github.com/"]\nsslVerify = true\n')
            with self.assertRaises(ValueError):driver.validate_source(source,'a'*40)

    def test_source_binding_uses_original_git_bytes_and_an_internal_common_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory).resolve()/'source'; source.mkdir()
            script = source/'hack/upgrade-validation/isolated_container.py'; script.parent.mkdir(parents=True)
            dockerfile = script.parent/'fixtures/native-tools.Dockerfile'; dockerfile.parent.mkdir()
            script.write_bytes(b'original driver\n'); dockerfile.write_bytes(b'original Dockerfile\n')
            helper=script.parent/'disconnected_runtime.py';helper.write_bytes(b'original runtime\n')
            go_helper=script.parent/'probe.go';go_helper.write_bytes(b'package main\n')
            executable=script.parent/'tool-without-suffix';executable.write_bytes(b'#!/bin/sh\nexit 0\n');executable.chmod(0o755)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(source), '-c', 'user.name=fixture', '-c',
                    'user.email=fixture@example.invalid', '-c', 'core.hooksPath=/dev/null', *args], stderr=subprocess.DEVNULL).decode().strip()
            git('init');git('remote','add','origin','https://github.com/goodrain/rainbond.git'); git('add', '.'); git('commit', '-m', 'test: original source')
            commit = git('rev-parse', 'HEAD')
            with patch.object(driver, '__file__', str(script)), patch.object(driver, 'DOCKERFILE', dockerfile):
                driver.validate_source(source, commit)
                helper.write_bytes(b'changed runtime with unchanged HEAD\n')
                with self.assertRaises(ValueError): driver.validate_source(source, commit)
                helper.write_bytes(b'original runtime\n')
                for target in (go_helper,executable):
                    original=target.read_bytes();target.write_bytes(original+b'changed')
                    with self.assertRaises(ValueError):driver.validate_source(source,commit)
                    target.write_bytes(original)
                (script.parent/'extra_import.py').write_bytes(b'not reviewed\n')
                with self.assertRaises(ValueError): driver.validate_source(source, commit)
                (script.parent/'extra_import.py').unlink()
                original_config=(source/'.git/config').read_text()
                (source/'.git/config').write_text(original_config.replace('url = https://github.com/goodrain/rainbond.git',
                    'url = "https://$USER:$CHECKOUT_PASSWORD@github.com/goodrain/rainbond.git"'))
                with self.assertRaises(ValueError):driver.validate_source(source,commit)
                (source/'.git/config').write_text(original_config)
                (source/'.git/config').write_text((source/'.git/config').read_text()+'\n[url "https://$USER:$CHECKOUT_PASSWORD@github.com/"]\ninsteadOf = https://github.com/\n')
                with self.assertRaises(ValueError): driver.validate_source(source, commit)
                git('config','--remove-section','url.https://$USER:$CHECKOUT_PASSWORD@github.com/')
                script.write_bytes(b'original driver\n\n')
                with self.assertRaises(ValueError): driver.validate_source(source, commit)

    def test_default_kubeconfig_is_rejected_without_reading_it(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve(); (home/'.kube').mkdir(); (home/'.kube/config').touch()
            with patch.object(driver.Path, 'home', return_value=home), self.assertRaises(ValueError):
                driver.validate_outer(self.environment(Path('/runner/temp')), 'arm64', 'a'*40, system='Linux', machine='aarch64')


class ContainerLifecycleTests(unittest.TestCase):
    MANIFEST = {'fixture.py': {'sha256': 'a'*64, 'git_blob': 'a'*40, 'mode': '100644'}}
    def setUp(self):
        for patcher in (patch.object(driver,'validate_source',return_value=self.MANIFEST),
                        patch.object(driver,'stage_payload',side_effect=self.fake_stage),
                        patch.object(driver,'_cleanup_inner',return_value=True)):
            patcher.start();self.addCleanup(patcher.stop)

    def fake_stage(self,context,original):
        inner=Path(context['inner_root']);(inner/'control').mkdir(parents=True);(inner/'public').mkdir();(inner/'private').mkdir()
        value=copy.deepcopy(original);value['output']=str(inner/'public/evidence')
        value['business_context'].update(private_root=str(inner/'private/business'),session_file=str(inner/'private/business/session.json'))
        return value

    def context(self, root):
        value={'owner': 'rbacc123a1-'+'a'*12, 'name': 'rbacc123a1-'+'a'*12+'-host',
                'network': 'rbacc123a1-'+'a'*12+'-network', 'tool_image': 'sha256:'+'b'*64,
                'base_image_id': 'sha256:'+'c'*64, 'endpoint': 'unix:///var/run/docker.sock',
                'architecture': 'arm64', 'source': str(root/'source'), 'runner_temp': str(root),
                'work': str(root/'work'), 'node_bin': str(root/'node/bin'), 'uid': 1001, 'gid': 1001,
                'environment': ContainerBoundaryTests().environment(root),
                'outer_namespaces': {'net': 'net:[1]', 'pid': 'pid:[2]', 'mnt': 'mnt:[3]', 'cgroup': 'cgroup:[4]'},
                'expected': {'source_commits': {'rainbond': 'a'*40}, 'execution_scenario': 'current-candidate'}, 'tools': {'tool_lock_sha256': 'd'*64},
                'source_manifest_sha256':driver.source_manifest_sha256(self.MANIFEST),'inner_root':str(root/'work/inner')}
        value['binds']=[{'source':value[name],'target':value[name],'readonly':readonly,'kind':kind}
                       for name,readonly,kind in [('source',True,'source'),('node_bin',True,'node'),('inner_root',False,'inner')]]
        return value

    def payload(self, root):
        return {'folder': str(root/'package'), 'architecture': 'arm64', 'expected': {'source_commits': {'rainbond': 'a'*40}, 'execution_scenario': 'current-candidate'},
                'output': str(root/'evidence'), 'assets': {}, 'entrypoints': {'directory': str(root/'entrypoints')},
                'business_context': {'private_root': str(root/'private'), 'session_file': str(root/'private/session.json')}}

    def inspection(self, context):
        return {'Id': '1'*64, 'Name': '/'+context['name'], 'Config': {'Labels': {driver.LABEL: context['owner']},
                           'Env': [key+'='+value for key, value in driver.child_environment(context['environment'], context['node_bin']).items()]}, 'State': {'Running': True},
                'HostConfig': {'Privileged': True, 'NetworkMode': context['network'], 'PidMode': '',
                               'CgroupnsMode': 'private', 'Dns': ['192.0.2.53'], 'PortBindings': {}, 'PublishAllPorts': False},
                'Mounts': [{'Type':'bind','Source':row['source'],'Destination':row['target'],'RW':not row['readonly'],
                            'Propagation':'rprivate'} for row in context['binds']],
                'NetworkSettings':{'Ports':{},'Networks':{context['network']:{'IPAddress':'172.31.0.2','NetworkID':'2'*64}}}}

    def test_container_argv_has_only_private_namespaces_and_the_three_scoped_binds(self):
        context = self.context(Path('/runner/temp'))
        arguments = driver.container_argv(context)
        self.assertIn('--privileged', arguments)
        self.assertIn('--cgroupns=private', arguments)
        self.assertIn('--dns=192.0.2.53', arguments)
        self.assertNotIn('--network=host', arguments)
        self.assertNotIn('--pid=host', arguments)
        self.assertNotIn('/var/run/docker.sock', ' '.join(arguments))
        self.assertFalse(any('/sys/fs/cgroup' in value and 'src=' in value for value in arguments))
        binds = [arguments[index+1] for index, value in enumerate(arguments) if value == '--mount']
        self.assertEqual(len(binds), 3)
        self.assertEqual(sum('readonly' in value for value in binds), 2)
        self.assertIn(context['runner_temp'], binds[-1])
        self.assertFalse(any('src='+context['runner_temp']+',' in value for value in binds))

    def test_inspection_rejects_host_network_host_pid_foreign_mount_or_namespace_alias(self):
        context = self.context(Path('/runner/temp'))
        valid = self.inspection(context)
        driver.validate_inspection(valid, context)
        for field, value in [('NetworkMode', 'host'), ('PidMode', 'host'), ('CgroupnsMode', 'host')]:
            changed = copy.deepcopy(valid); changed['HostConfig'][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError): driver.validate_inspection(changed, context)
        changed = copy.deepcopy(valid); changed['Mounts'].append({'Type': 'bind', 'Source': '/var/run/docker.sock', 'Destination': '/socket', 'RW': True})
        with self.assertRaises(ValueError): driver.validate_inspection(changed, context)
        changed = copy.deepcopy(valid); changed['HostConfig']['Dns'] = ['8.8.8.8']
        with self.assertRaises(ValueError): driver.validate_inspection(changed, context)
        changed = copy.deepcopy(valid); changed['Config']['Env'].append('HTTPS_PROXY=$PRIVATE_PROXY')
        with self.assertRaises(ValueError): driver.validate_inspection(changed, context)
        inner = {'net': 'net:[5]', 'pid': 'pid:[6]', 'mnt': 'mnt:[7]', 'cgroup': 'cgroup:[8]'}
        driver.validate_namespaces(context['outer_namespaces'], inner)
        with self.assertRaises(ValueError): driver.validate_namespaces(context['outer_namespaces'], context['outer_namespaces'])

    def test_actual_inspection_builds_the_ownership_bridge_and_rejects_forged_bindings(self):
        context = self.context(Path('/runner/temp'))
        inner = {name: name+':['+str(index+10)+']' for index, name in enumerate(driver.NAMESPACE_NAMES)}
        inspected = self.inspection(context)
        network = {'Id': '2'*64, 'Name': context['network'], 'Labels': {driver.LABEL: context['owner']},
                   'Internal': True, 'Driver': 'bridge', 'Containers': {'1'*64: {'Name': context['name']}}}
        actual = driver.observed_ownership(context, inspected, network, inner)
        self.assertEqual(actual['container_id'], inspected['Id'])
        self.assertEqual(actual['network_id'], network['Id'])
        self.assertEqual(actual['owner'], context['owner'])
        self.assertEqual(actual['run_id'], 123)
        self.assertEqual(actual['run_attempt'], 1)
        self.assertEqual(actual['actor_container_ids'], [inspected['Id']])
        self.assertEqual(actual['inner_namespaces'], inner)
        driver.validate_ownership(actual, context['environment'], inner, context['name'])
        for key, value in [('run_attempt', 10), ('owner', 'rbacc123a1'), ('container_id', '3'*64),
                           ('inner_namespaces', context['outer_namespaces']), ('published_ports', ['8080'])]:
            changed = copy.deepcopy(actual); changed[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                driver.validate_ownership(changed, context['environment'], inner, context['name'])
        for change in ('foreign-label', 'foreign-network', 'extra-actor', 'published-port'):
            changed, net = copy.deepcopy(inspected), copy.deepcopy(network)
            if change == 'foreign-label': net['Labels'][driver.LABEL] = 'foreign'
            elif change == 'foreign-network': changed['NetworkSettings']['Networks'][context['network']]['NetworkID'] = 'f'*64
            elif change == 'extra-actor': net['Containers']['4'*64] = {'Name':'other'}
            else: changed['NetworkSettings']['Ports'] = {'80/tcp':[{'HostIp':'0.0.0.0','HostPort':'8080'}]}
            with self.subTest(change=change), self.assertRaises(ValueError):
                driver.observed_ownership(context, changed, net, inner)

    def test_unknown_scenario_is_rejected_before_any_container_or_network_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();context=self.context(root);Path(context['work']).mkdir()
            payload=self.payload(root);payload['expected']['execution_scenario']='arbitrary-module'
            engine,calls=self.engine(context,payload)
            with patch.object(driver,'validate_outer'),patch.object(driver,'docker',side_effect=engine),self.assertRaises(ValueError):
                driver.run_in_container(context,payload)
            self.assertFalse(any(row[0]=='run' or row[:2]==['network','create'] for row in calls))

    def test_payload_never_contains_environment_tokens_commands_or_outer_private_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); context = self.context(root)
            payload = {'folder': str(root/'package'), 'architecture': 'arm64', 'expected': {'source_commits': {'rainbond': 'a'*40}, 'execution_scenario': 'current-candidate'},
                       'output': str(root/'evidence'), 'assets': {}, 'entrypoints': {'directory': str(root/'entrypoints')},
                       'business_context': {'private_root': str(root/'private'), 'session_file': str(root/'private/session.json')}}
            driver.validate_payload(context, payload)
            for addition in ({'environment': {'GH_TOKEN': '$GH_TOKEN'}}, {'command': ['arbitrary']}, {'authorization': '$REGION_AUTHORIZATION'}):
                with self.assertRaises(ValueError): driver.validate_payload(context, {**payload, **addition})
            changed = copy.deepcopy(payload); changed['assets']['api_token'] = '$REGION_AUTHORIZATION'
            with self.assertRaises(ValueError): driver.validate_payload(context, changed)
            changed = copy.deepcopy(payload); changed['output'] = str(root)
            with self.assertRaises(ValueError): driver.validate_payload(context, changed)
            changed = copy.deepcopy(payload); changed['output'] = str(root/'child/../../outside')
            with self.assertRaises(ValueError): driver.validate_payload(context, changed)

    # capability_id: rainbond.upgrade-validation.container-owned-cleanup
    def test_cleanup_is_by_original_id_and_owned_label_and_never_removes_the_base(self):
        context = self.context(Path('/runner/temp'))
        label = {driver.LABEL: context['owner']}
        with patch.object(driver, 'docker', return_value=json.dumps([{'Id': 'actual-container-id', 'Config': {'Labels': label}}])) as call:
            self.assertTrue(driver.remove_owned(context, 'container', context['name']))
            self.assertEqual(call.call_args.args[1], ['container', 'rm', '-f', 'actual-container-id'])
        with patch.object(driver, 'docker', return_value=json.dumps([{'Id': context['base_image_id'], 'Config': {'Labels': {}}}])) as call:
            self.assertFalse(driver.remove_owned(context, 'image', context['base_image_id']))
            self.assertEqual(call.call_count, 1)

    def engine(self, context, payload, *, alias_namespace=False):
        calls = []
        def docker(candidate, arguments, **kwargs):
            calls.append(arguments)
            if arguments[0] == 'info': return '{"OSType":"linux","Architecture":"arm64"}'
            if arguments[:2] == ['network', 'create']: return '2'*64
            if arguments[0] == 'run': return '1'*64
            if arguments[:2] == ['container', 'inspect']:
                return json.dumps([self.inspection(context)])
            if arguments[:2] == ['network', 'inspect']:
                return json.dumps([{'Id': '2'*64, 'Name': context['network'], 'Labels': {driver.LABEL: context['owner']},'Internal':True,'Driver':'bridge','Containers':{'1'*64:{'Name':context['name']}}}])
            if arguments[:2] == ['image', 'inspect']:
                return json.dumps([{'Id': context['tool_image'], 'Config': {'Labels': {driver.LABEL: context['owner']}}}])
            if len(arguments) > 1 and arguments[1] == 'rm': return ''
            if 'systemctl' in arguments: return 0, 'running'
            if arguments[0] == 'exec' and '-c' in arguments:
                return json.dumps(context['outer_namespaces'] if alias_namespace else {name: name+':['+str(index+10)+']'
                                for index, name in enumerate(driver.NAMESPACE_NAMES)})
            if arguments[0] == 'exec' and 'child' in arguments:
                actual=json.loads(Path(arguments[arguments.index('--payload')+1]).read_text())['payload']
                output = Path(actual['output']); output.mkdir()
                result = {'kind': 'rainbond-disconnected-runtime-evidence', 'ready': False,
                          'platform_deployed': False, 'evidence_paths': [str(output/'runtime-result.json')]}
                (output/'runtime-result.json').write_text(json.dumps({'kind':'rainbond-disconnected-runtime-evidence','ready':False,'platform_deployed':False}))
                (output/'container-result.json').write_text(json.dumps({'kind': 'rainbond-container-execution-result', 'runtime': result}))
                return 1, ''
            raise AssertionError('unexpected lifecycle command')
        return docker, calls

    def test_lifecycle_records_incomplete_runtime_and_cleans_only_original_owned_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); context = self.context(root); Path(context['work']).mkdir()
            payload = self.payload(root); engine, calls = self.engine(context, payload)
            with patch.object(driver, 'validate_outer'), patch.object(driver, 'namespaces', return_value=context['outer_namespaces']),\
                 patch.object(driver, 'docker', side_effect=engine), patch.object(driver, '_chown_public') as chown:
                result = driver.run_in_container(context, payload)
            self.assertFalse(result['ready']); self.assertFalse(result['platform_deployed'])
            self.assertEqual(result['child_exit_code'], 1)
            chown.assert_called_once();self.assertNotEqual(chown.call_args.args[1]['output'],payload['output'])
            removed = [arguments for arguments in calls if len(arguments)>1 and arguments[1]=='rm']
            self.assertEqual([item[0] for item in removed], ['container', 'network', 'image'])
            self.assertNotIn(context['base_image_id'], json.dumps(removed))
            self.assertTrue(all(json.loads((Path(context['work'])/'container-cleanup.json').read_text())[key]
                                for key in ('container','network','tool_image','public_output_owned')))

    def test_namespace_alias_failure_still_cleans_and_never_invokes_child_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve(); context=self.context(root); Path(context['work']).mkdir()
            payload=self.payload(root); engine,calls=self.engine(context,payload,alias_namespace=True)
            with patch.object(driver,'validate_outer'), patch.object(driver,'namespaces',return_value=context['outer_namespaces']),\
                 patch.object(driver,'docker',side_effect=engine), patch.object(driver,'_chown_public'), self.assertRaises(ValueError):
                driver.run_in_container(context,payload)
            self.assertFalse(any('child' in row for row in calls))
            self.assertEqual(sum(len(row)>1 and row[1]=='rm' for row in calls),3)

    def test_source_manifest_drift_blocks_start_even_with_the_same_declared_head(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();context=self.context(root);Path(context['work']).mkdir()
            payload=self.payload(root);engine,calls=self.engine(context,payload)
            with patch.object(driver,'validate_outer'),patch.object(driver,'validate_source',return_value={'changed.py':{'sha256':'f'*64}}),\
                 patch.object(driver,'docker',side_effect=engine),self.assertRaises(ValueError):
                driver.run_in_container(context,payload)
            self.assertFalse(any(row[0]=='run' or row[:2]==['network','create'] for row in calls))

    def test_invalid_payload_still_removes_prepared_owned_tool_image_without_chown_or_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();context=self.context(root);Path(context['work']).mkdir()
            payload={**self.payload(root),'authorization':'$REGION_AUTHORIZATION'}
            engine,calls=self.engine(context,payload)
            with patch.object(driver,'validate_outer'),patch.object(driver,'docker',side_effect=engine),\
                 patch.object(driver,'_chown_public') as chown,self.assertRaises(ValueError):
                driver.run_in_container(context,payload)
            chown.assert_not_called()
            self.assertFalse(any(row[0]=='run' or row[:2]==['network','create'] for row in calls))
            self.assertIn(['image','rm',context['tool_image']],calls)

    def test_docker_commands_use_an_empty_owned_client_config_and_not_outer_proxy_config(self):
        context=self.context(Path('/runner/temp'))
        with patch.dict(os.environ,{'DOCKER_CONTEXT':'changed-remote','DOCKER_HOST':'ssh://customer','HTTP_PROXY':'$PRIVATE_PROXY',
                                    'DOCKER_CONFIG':'/outer/credential-config'}), patch.object(driver,'run_command',return_value='{}') as run:
            driver.docker(context,['info'])
        self.assertEqual(run.call_args.args[0][:3],['docker','--host',context['endpoint']])
        self.assertEqual(run.call_args.kwargs['environment']['DOCKER_CONFIG'],str(Path(context['work'])/'docker-config'))
        self.assertNotIn('HTTP_PROXY',run.call_args.kwargs['environment'])
        self.assertNotIn('DOCKER_CONTEXT',run.call_args.kwargs['environment'])


class ContainerPreparationTests(unittest.TestCase):
    @staticmethod
    def elf(architecture):
        header=bytearray(64); header[:6]=b'\x7fELF\x02\x01'; header[18:20]=struct.pack('<H',62 if architecture=='amd64' else 183)
        return bytes(header)

    def test_preparation_requires_native_cached_base_and_the_external_original_tool_lock_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve(); node=root/'node22/bin/node'; node.parent.mkdir(parents=True); node.write_bytes(self.elf('arm64'))
            lock=ContainerBoundaryTests().lock(); path=root/'lock.json'; path.write_text(json.dumps(lock))
            env={**ContainerBoundaryTests().environment(root),'PATH':str(node.parent),'DOCKER_HOST':'unix:///tmp/test.sock',
                 'ACCEPTANCE_CONTAINER_BASE_IMAGE':lock['base_image'],'ACCEPTANCE_CONTAINER_TOOL_LOCK':str(path),
                 'ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256':hashlib.sha256(path.read_bytes()).hexdigest(),'GITHUB_TOKEN':'$GITHUB_TOKEN'}
            def docker(context,arguments,**kwargs):
                if arguments[0]=='info':return '{"OSType":"linux","Architecture":"arm64"}'
                return json.dumps([{'Os':'linux','Architecture':'arm64','Id':'sha256:'+'d'*64}])
            with patch.object(driver,'validate_outer'),patch.object(driver,'validate_source',return_value=ContainerLifecycleTests.MANIFEST),patch.object(driver,'namespaces',return_value={}),\
                 patch.object(driver,'docker',side_effect=docker),patch.object(driver.shutil,'which',return_value=str(node)),\
                 patch.object(driver,'run_command',return_value='v22.22.1'),patch.object(driver,'_tool_image',return_value={'tool_lock_sha256':env['ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256']}):
                result=driver.prepare_container('arm64',{'source_commits':{'rainbond':'a'*40},'execution_scenario':'current-candidate'},root/'work',env)
                self.assertNotIn('GITHUB_TOKEN',result['environment'])
                self.assertEqual(json.loads((root/'work/docker-config/config.json').read_text()),{'auths':{},'proxies':{}})
                with self.assertRaises(ValueError):driver.prepare_container('arm64',{'source_commits':{'rainbond':'a'*40},'execution_scenario':'current-candidate'},root/'work',env)
                with self.assertRaises(ValueError):driver.prepare_container('arm64',{'source_commits':{'rainbond':'a'*40},'execution_scenario':'current-candidate'},root/'bad-work',{**env,'ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256':'0'*64})

    def test_native_helm_download_checks_original_archive_hash_and_elf_architecture(self):
        output=io.BytesIO()
        with tarfile.open(fileobj=output,mode='w:gz') as archive:
            member=tarfile.TarInfo('linux-arm64/helm'); body=self.elf('arm64'); member.size=len(body); archive.addfile(member,io.BytesIO(body))
        raw=output.getvalue()
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,size):return raw
        opener=type('Opener',(),{'open':lambda *args,**kwargs:Response()})()
        with tempfile.TemporaryDirectory() as directory,patch.object(driver.urllib.request,'build_opener',return_value=opener):
            path=Path(directory)/'helm'
            record={'url':'https://get.helm.sh/helm-v3.18.0-linux-arm64.tar.gz','sha256':hashlib.sha256(raw).hexdigest()}
            driver._helm(record,'arm64',path);self.assertEqual(path.read_bytes(),self.elf('arm64'))
            with self.assertRaises(ValueError):driver._helm({**record,'sha256':'0'*64},'arm64',path)
            with self.assertRaises(ValueError):driver._elf(self.elf('amd64'),'arm64')

    def test_tool_image_build_is_pinned_records_actual_package_bytes_and_only_removes_owned_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve(); context=ContainerLifecycleTests().context(root); Path(context['work']).mkdir()
            lock=ContainerBoundaryTests().lock(); record=lock['architectures']['arm64']; raw=json.dumps(lock).encode()
            ca=root/'public-ca.crt';ca.write_bytes(b'public CA fixture only')
            installed=''.join(name+'='+version+'\n' for name,version in sorted(record['packages'].items())).encode()
            calls=[]
            def engine(candidate,args,**kwargs):
                calls.append(args)
                if args[0]=='build':return ''
                if args[:2]==['image','inspect']:
                    return json.dumps([{'Os':'linux','Architecture':'arm64','Id':'sha256:'+'f'*64,'Config':{'Labels':{driver.LABEL:context['owner']}}}])
                if args[0]=='run':return installed
                if args[:2]==['container','inspect']:
                    return json.dumps([{'Id':'owned-probe-id','Config':{'Labels':{driver.LABEL:context['owner']}}}])
                if args[:2]==['container','rm']:return ''
                raise AssertionError('unexpected tool build operation')
            def helm(value,arch,destination):destination.write_bytes(self.elf(arch))
            with patch.object(driver,'CA_BUNDLE',ca),patch.object(driver,'_helm',side_effect=helm),patch.object(driver,'docker',side_effect=engine):
                receipt=driver._tool_image(context,lock,raw,record)
            self.assertEqual(receipt['installed_packages_sha256'],hashlib.sha256(installed).hexdigest())
            self.assertEqual(receipt['tool_lock_sha256'],hashlib.sha256(raw).hexdigest())
            self.assertFalse(receipt['images_pushed'])
            build=calls[0];self.assertIn('--pull=false',build);self.assertNotIn('--push',build)
            self.assertIn(lock['base_image'], ' '.join(build))
            sources=(Path(context['work'])/'tools-build/ubuntu.sources').read_text()
            self.assertIn('https://snapshot.ubuntu.com/ubuntu/'+lock['snapshot'],sources)
            self.assertIn('Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg',sources)
            self.assertEqual(calls[-1],['container','rm','-f','owned-probe-id'])


class ChildPayloadTests(unittest.TestCase):
    def execute_child_fixture(self, scenario, *, complete=False, tamper=None):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve(); lifecycle=ContainerLifecycleTests();context=lifecycle.context(root)
            context['source']=str(driver.SOURCE);payload=lifecycle.payload(root)
            payload['expected']['execution_scenario']=scenario
            carrier={'schema_version':1,'container':{key:context[key] for key in
                ('architecture','source','runner_temp','node_bin','outer_namespaces','tools','uid','gid','source_manifest_sha256')},'payload':payload}
            carrier['container']['node_ip']='172.31.0.2'
            inner={name:name+':['+str(index+10)+']' for index,name in enumerate(driver.NAMESPACE_NAMES)}
            network={'Id':'2'*64,'Name':context['network'],'Labels':{driver.LABEL:context['owner']},
                     'Internal':True,'Driver':'bridge','Containers':{'1'*64:{'Name':context['name']}}}
            ownership=driver.observed_ownership(context,lifecycle.inspection(context),network,inner)
            carrier['container']['ownership']=copy.deepcopy(ownership)
            if tamper: tamper(carrier)
            path=root/'child-payload.json';path.write_text(json.dumps(carrier))
            original_text=Path.read_text;original_file=Path.is_file
            def text(candidate,*args,**kwargs):
                if str(candidate)=='/proc/1/comm':return 'systemd\n'
                if str(candidate)=='/etc/os-release':return 'ID=ubuntu\nVERSION_ID="24.04"\n'
                return original_text(candidate,*args,**kwargs)
            def is_file(candidate):return True if str(candidate)=='/.dockerenv' else original_file(candidate)
            calls=[]
            def execute(module):
                def invoke(folder,arch,expected,output,**kwargs):
                    calls.append(module)
                    self.assertEqual(module, 'disconnected_runtime' if scenario=='current-candidate' else 'legacy_journey')
                    self.assertEqual(kwargs['business_context'],payload['business_context'])
                    self.assertEqual(kwargs['ownership'],ownership)
                    self.assertEqual(expected['execution_scenario'],scenario)
                    self.assertNotIn('GITHUB_TOKEN',kwargs['environment'])
                    self.assertEqual(kwargs['environment']['ACCEPTANCE_CONTAINER_OUTER_NETNS'],context['outer_namespaces']['net'])
                    self.assertEqual(os.environ['ACCEPTANCE_CONTAINER_OUTER_NETNS'],context['outer_namespaces']['net'])
                    output=Path(output);output.mkdir()
                    result={'kind':'rainbond-disconnected-runtime-evidence','ready':False,'platform_deployed':complete,
                            'scenario':scenario,'scenario_ready':complete,'evidence_paths':[str(output/'runtime-result.json')]}
                    (output/'runtime-result.json').write_text(json.dumps(result));return result
                return invoke
            modules={name:types.SimpleNamespace(run=execute(name)) for name in ('disconnected_runtime','legacy_journey')}
            with patch.dict(os.environ,{**driver.child_environment(context['environment'],context['node_bin']),
                                        'ACCEPTANCE_CONTAINER_OUTER_NETNS':'net:[99999]'},clear=True),                 patch.object(driver.os,'geteuid',return_value=0),                 patch.object(driver.os,'uname',return_value=types.SimpleNamespace(nodename=context['name'])),                 patch.object(driver,'namespaces',return_value=inner),                 patch.object(driver.Path,'read_text',text),patch.object(driver.Path,'is_file',is_file),                 patch.object(driver,'validate_outer') as outer,                 patch.object(driver,'validate_source',return_value=ContainerLifecycleTests.MANIFEST),                 patch.object(driver,'run_command',return_value='[{"addr_info":[{"family":"inet","local":"172.31.0.2"}]}]'),                 patch.dict(sys.modules,modules):
                code=driver.main(['child','--payload',str(path)])
            outer.assert_called_once()
            result=json.loads((Path(payload['output'])/'container-result.json').read_text())
            isolation=json.loads((Path(payload['output'])/'container-isolation.json').read_text())
            return code,result,isolation,calls

    def test_child_records_only_sanitized_runtime_and_namespace_evidence(self):
        code,result,isolation,calls=self.execute_child_fixture('current-candidate')
        self.assertEqual(code,1)
        self.assertEqual(result['kind'],'rainbond-container-execution-result')
        self.assertFalse(result['runtime']['ready'])
        self.assertNotEqual(isolation['outer_namespaces'],isolation['inner_namespaces'])
        self.assertEqual(isolation['blackhole_dns'],'192.0.2.53')
        self.assertEqual(calls,['disconnected_runtime'])

    def test_dispatches_each_supported_scenario_with_the_verified_actual_ownership(self):
        for scenario,module in (('current-candidate','disconnected_runtime'),('controlled-official612','legacy_journey')):
            with self.subTest(scenario=scenario):
                code,result,isolation,calls=self.execute_child_fixture(scenario,complete=True)
                self.assertEqual(code,0)
                self.assertFalse(result['runtime']['ready'])
                self.assertTrue(result['runtime']['scenario_ready'])
                self.assertEqual(calls,[module])
                self.assertEqual(isolation['execution_scenario'],scenario)
                if scenario=='controlled-official612':
                    self.assertEqual(isolation['network_isolation_basis'],'docker_internal+readonly_pod_probes')
                    self.assertFalse(isolation['network_fence_confined_to_child_namespace'])

    def test_child_rejects_an_aliased_namespace_foreign_actor_or_changed_inspection(self):
        def changed_namespace(carrier): carrier['container']['ownership']['inner_namespaces']['net']='net:[999]'
        def changed_attempt(carrier): carrier['container']['ownership']['run_attempt']=10
        def changed_label(carrier): carrier['container']['ownership']['inspection']['container_label']='foreign'
        def changed_scope(carrier): carrier['payload']['expected']['execution_scenario']='arbitrary-module'
        for tamper in (changed_namespace,changed_attempt,changed_label,changed_scope):
            with self.subTest(tamper=tamper.__name__),self.assertRaises(ValueError):
                self.execute_child_fixture('controlled-official612',tamper=tamper)

    def test_public_output_ownership_worker_never_touches_private_or_session_and_refuses_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();output=root/'evidence';output.mkdir();(output/'public.json').write_text('{}')
            private=output/'private';private.mkdir();session=private/'session.json';session.write_text('private fixture marker')
            before=session.stat().st_ctime_ns
            value={'base':str(root),'output':str(output),'uid':os.getuid(),'gid':os.getgid()}
            done=subprocess.run([sys.executable,'-c',driver.CHOWN_CODE],input=json.dumps(value).encode(),capture_output=True)
            self.assertEqual(done.returncode,0)
            self.assertEqual(session.stat().st_ctime_ns,before)
            (output/'linked-directory').symlink_to(private,target_is_directory=True)
            done=subprocess.run([sys.executable,'-c',driver.CHOWN_CODE],input=json.dumps(value).encode(),capture_output=True)
            self.assertNotEqual(done.returncode,0)


class NarrowInputStageTests(unittest.TestCase):
    def fixture(self, directory):
        root=Path(directory).resolve();outer=root/'outer-temp';outer.mkdir();source=root/'checkout';source.mkdir()
        context=ContainerLifecycleTests().context(outer);context['source']=str(source);Path(context['work']).mkdir()
        modules=source/driver.NODE_RELATIVE;package=modules/'@playwright/test/package.json';package.parent.mkdir(parents=True);package.write_text('{"version":"1.58.2"}')
        lock=source/'hack/upgrade-validation/pnpm-lock.yaml';lock.write_text('reviewed public tool lock\n')
        helper_root=outer/'helper-private';api=helper_root/'api';api.mkdir(parents=True)
        (helper_root/'package.json').write_text('{"type":"module"}\n')
        checkout=helper_root/'checkout/.git';checkout.mkdir(parents=True);(checkout/'config').write_text('outer authentication canary; never mount')
        pins={'repository':'goodrain/rainbond-e2e-tests','commit':'a'*40,'files':{}}
        for name in ('client.ts','apps.api.ts','components.api.ts','source-build.api.ts','lifecycle.api.ts'):
            path=api/name;path.write_text('export const fixture = true;\n');pins['files'][name]=hashlib.sha256(path.read_bytes()).hexdigest()
        (source/'hack/upgrade-validation/private-helper-pins.json').write_text(json.dumps(pins))
        link=source/driver.API_RELATIVE;link.parent.mkdir();link.symlink_to(api,target_is_directory=True)
        def sums_folder(name):
            folder=outer/name;folder.mkdir();(folder/'payload.tar').write_bytes(b'large payload fixture; do not copy')
            raw=hashlib.sha256((folder/'payload.tar').read_bytes()).hexdigest()+'  payload.tar\n';(folder/'SHA256SUMS').write_text(raw)
            return folder,hashlib.sha256((folder/'SHA256SUMS').read_bytes()).hexdigest()
        current,current_sha=sums_folder('current');baseline,baseline_sha=sums_folder('baseline')
        material={'current_folder':str(current),'current_sums_sha256':current_sha,'baseline_folder':str(baseline),'baseline_sums_sha256':baseline_sha}
        for name in ('platform','public_trust','candidate_values'):
            path=outer/(name+'.json');path.write_text('{}');material[name]=str(path)
        material['candidate_values_sha256']=hashlib.sha256(Path(material['candidate_values']).read_bytes()).hexdigest()
        for name in ('environment_a','environment_b'):
            path=outer/(name+'.tar');path.write_bytes(name.encode());material[name]={'archive':str(path),'archive_ref':{'sha256':hashlib.sha256(path.read_bytes()).hexdigest()},
                'dependency_mirrors':{'arm64':'file://../../../../grdata/cnb/releases/'+('a'*64)+'/arm64'}}
        fixture=outer/'fixtures';fixture.mkdir();(fixture/'npm.tgz').write_bytes(b'public dependency fixture')
        inventory={'files':{'npm.tgz':{'sha256':hashlib.sha256((fixture/'npm.tgz').read_bytes()).hexdigest(),'size':(fixture/'npm.tgz').stat().st_size}}}
        (fixture/'fixture-lock.json').write_text(json.dumps(inventory));material['fixture_root']=str(fixture)
        entry=outer/'entrypoints';entry.mkdir();(entry/'install.sh').write_text('reviewed public script\n')
        manifest={'files':{'install.sh':{'sha256':hashlib.sha256((entry/'install.sh').read_bytes()).hexdigest(),'size':(entry/'install.sh').stat().st_size}}}
        (entry/'entrypoints.json').write_text(json.dumps(manifest))
        private=outer/'business-private';private.mkdir();(private/'outer-auth.env').write_text('outer-only canary')
        original_output=outer/'evidence'
        business={'private_root':str(private),'session_file':str(private/'session.json'),'output':str(original_output/'business'),
            'sources':{},'fixture_root':str(fixture),'fixture_lock_sha256':hashlib.sha256((fixture/'fixture-lock.json').read_bytes()).hexdigest(),
            'helper_pins':pins['files'],'helper_commit':pins['commit'],'preparation':{'source_sha256':{'pnpm-lock.yaml':hashlib.sha256(lock.read_bytes()).hexdigest()}}}
        payload={'folder':str(current),'architecture':'arm64','expected':{**context['expected'],'entrypoints_sha256':hashlib.sha256((entry/'entrypoints.json').read_bytes()).hexdigest()},
            'output':str(original_output),'business_context':business,'entrypoints':{'directory':str(entry)},
            'assets':{'materialized':material,'original_inputs':{'platform':{'archive_ref':{'sha256':hashlib.sha256(Path(material['platform']).read_bytes()).hexdigest()}},
                'public_trust_ref':{'sha256':hashlib.sha256(Path(material['public_trust']).read_bytes()).hexdigest()}}}}
        return context,payload

    # capability_id: rainbond.upgrade-validation.container-narrow-inputs
    def test_only_verified_ro_inputs_and_fresh_inner_rw_are_visible_not_outer_auth_or_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            context,payload=self.fixture(directory);original=copy.deepcopy(payload)
            mapped=driver.stage_payload(context,payload)
            self.assertEqual(payload,original)
            rw=[row for row in context['binds'] if not row['readonly']]
            self.assertEqual([row['source'] for row in rw],[context['inner_root']])
            mounted={row['source'] for row in context['binds']}
            self.assertNotIn(context['runner_temp'],mounted)
            self.assertNotIn(payload['business_context']['private_root'],mounted)
            self.assertFalse(any(path.endswith('/checkout/.git') or path.endswith('/helper-private') for path in mounted))
            self.assertTrue(mapped['output'].startswith(context['inner_root']+'/public/'))
            self.assertTrue(mapped['business_context']['private_root'].startswith(context['inner_root']+'/private/'))
            self.assertEqual(mapped['assets']['materialized']['environment_a']['dependency_mirrors'],payload['assets']['materialized']['environment_a']['dependency_mirrors'])
            copied=[path.name for path in Path(context['inner_root']).rglob('*') if path.is_file()]
            self.assertNotIn('payload.tar',copied);self.assertNotIn('outer-auth.env',copied)
            self.assertEqual(sum(name=='reporter.mjs' for name in copied),1)

    def supplemental_fixture(self, directory):
        context,payload=self.fixture(directory)
        root=Path(context['runner_temp'])
        def original(name, body):
            path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(body)
            checksum=hashlib.sha256(body).hexdigest()
            reference={'kind':'github_artifact','repository':'goodrain/rainbond','run_id':7,'attempt':1,
                       'artifact_id':8,'name':'original-inputs','file':name,'sha256':checksum,'size':len(body)}
            return path,reference
        wrong,wrong_ref=original('negative-assets/platform-only-amd64.tar',b'original signed wrong-architecture bytes')
        wrong_ref['file']='original-signer/platform-amd64.tar'
        payload['assets']['negative_inputs']={'wrong_architecture':{'status':'materialized','complete':True,
            'materialized':{'archive':str(wrong),'archive_ref':wrong_ref}}}
        baseline=root/'baseline-sourcebuild';baseline.mkdir()
        originals=[];mapped=[]
        for role in ('buildkit','app-base'):
            archive,reference=original('baseline-sourcebuild/'+role+'.oci.tar',('original '+role).encode())
            row={'archive_ref':reference,'sha256':reference['sha256'],'size':reference['size']}
            originals.append(row);mapped.append({'path':str(archive),**copy.deepcopy(row)})
        profile={'schema_version':1,'kind':'rainbond-official612-sourcebuild-materials','complete':True,
                 'archives':originals}
        receipt=baseline/'sourcebuild-original.json';receipt.write_text(json.dumps(profile,sort_keys=True)+'\n')
        payload['assets']['materialized']['baseline_sourcebuild']={'archives':mapped,'receipt_path':str(receipt),
            'receipt_sha256':hashlib.sha256(receipt.read_bytes()).hexdigest(),'original_profile':profile}
        blueprint,blueprint_ref=original('blueprint/original.json',b'{"mqRetention":{"enabled":true}}\n')
        materials=payload['assets']['materialized'];materials['bootstrap_blueprint']=str(blueprint)
        materials['bootstrap_blueprint_sha256']=blueprint_ref['sha256']
        payload['assets']['original_inputs']['bootstrap_blueprint_ref']=blueprint_ref
        for path in (wrong.parent,baseline,blueprint.parent):
            (path/'outer-auth-canary.env').write_text('not an approved mounted input')
        return context,payload

    def test_exact_original_supplemental_archives_receipt_and_blueprint_are_ro_file_mounts(self):
        with tempfile.TemporaryDirectory() as directory:
            context,payload=self.supplemental_fixture(directory)
            baseline=payload['assets']['materialized']['baseline_sourcebuild']
            original_path=Path(baseline['archives'][0]['path']);alias=original_path.with_name('downloaded-buildkit-original.oci.tar')
            original_path.rename(alias);baseline['archives'][0]['path']=str(alias)
            original=copy.deepcopy(payload);mapped=driver.stage_payload(context,payload)
            materials=payload['assets']['materialized'];baseline=materials['baseline_sourcebuild']
            expected={payload['assets']['negative_inputs']['wrong_architecture']['materialized']['archive'],
                      baseline['receipt_path'],materials['bootstrap_blueprint'],*(row['path'] for row in baseline['archives'])}
            rows={row['source']:row for row in context['binds']}
            self.assertTrue(expected <= rows.keys())
            for path in expected:
                self.assertTrue(rows[path]['readonly'])
                self.assertEqual(rows[path]['target'],path)
                self.assertTrue(Path(path).is_file())
                self.assertNotIn(str(Path(path).parent),rows)
            self.assertNotIn(context['runner_temp'],rows)
            self.assertEqual(payload,original)
            self.assertEqual(mapped['assets']['materialized'],materials)
            self.assertFalse(any(path.name=='buildkit.oci.tar' for path in Path(context['inner_root']).rglob('*')))

    def test_wrong_architecture_mount_requires_original_hash_size_and_regular_scoped_path(self):
        for change in ('hash','size','missing-size','directory','outside','unbounded-size','invalid-kind','foreign-repository'):
            with self.subTest(change=change),tempfile.TemporaryDirectory() as directory:
                context,payload=self.supplemental_fixture(directory)
                row=payload['assets']['negative_inputs']['wrong_architecture']['materialized']
                if change=='hash':Path(row['archive']).write_bytes(b'changed package')
                elif change=='size':row['archive_ref']['size']+=1
                elif change=='missing-size':row['archive_ref'].pop('size')
                elif change=='directory':row['archive']=str(Path(row['archive']).parent)
                elif change=='outside':
                    outside=Path(directory).resolve()/'outside.tar';outside.write_bytes(Path(row['archive']).read_bytes());row['archive']=str(outside)
                elif change=='invalid-kind':row['archive_ref']['kind']='unverified-local-file'
                elif change=='foreign-repository':row['archive_ref']['repository']='unrelated/fixture'
                else:row['archive_ref']['size']=40*1024**3+1
                with self.assertRaises(ValueError):driver.stage_payload(context,payload)

    def test_baseline_archive_ref_inventory_and_original_receipt_must_agree(self):
        for change in ('self-checksum','ref-file','extra-archive','duplicate-path','duplicate-original','receipt','receipt-profile','wrong-size','relative-receipt','relative-archive'):
            with self.subTest(change=change),tempfile.TemporaryDirectory() as directory:
                context,payload=self.supplemental_fixture(directory)
                material=payload['assets']['materialized']['baseline_sourcebuild']
                if change=='self-checksum':material['archives'][0]['sha256']='0'*64
                elif change=='ref-file':material['archives'][0]['archive_ref']['file']='unrelated.tar'
                elif change=='extra-archive':
                    extra=copy.deepcopy(material['archives'][0]);extra['path']=str(Path(extra['path']).parent/'outer-auth-canary.env');material['archives'].append(extra)
                elif change=='duplicate-path':material['archives'][1]['path']=material['archives'][0]['path']
                elif change=='duplicate-original':material['original_profile']['archives'].append(copy.deepcopy(material['original_profile']['archives'][0]))
                elif change=='receipt':Path(material['receipt_path']).write_text('{}')
                elif change=='receipt-profile':material['original_profile']['complete']=False
                elif change=='relative-receipt':material['receipt_path']='relative.json'
                elif change=='relative-archive':material['archives'][0]['path']='relative.tar'
                else:material['archives'][0]['size']+=1
                with self.assertRaises(ValueError):driver.stage_payload(context,payload)

    def test_new_blueprint_requires_its_protected_original_ref_and_complete_optional_pair(self):
        for change in ('hash','size','missing-ref','missing-path','missing-hash'):
            with self.subTest(change=change),tempfile.TemporaryDirectory() as directory:
                context,payload=self.supplemental_fixture(directory)
                materials=payload['assets']['materialized']
                if change=='hash':materials['bootstrap_blueprint_sha256']='f'*64
                elif change=='size':payload['assets']['original_inputs']['bootstrap_blueprint_ref']['size']+=1
                elif change=='missing-ref':payload['assets']['original_inputs'].pop('bootstrap_blueprint_ref')
                elif change=='missing-path':materials.pop('bootstrap_blueprint')
                else:materials.pop('bootstrap_blueprint_sha256')
                with self.assertRaises(ValueError):driver.stage_payload(context,payload)

    def test_pending_supplement_does_not_mount_an_unverified_download_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            context,payload=self.fixture(directory)
            directory=Path(context['runner_temp'])/'negative-assets';directory.mkdir()
            (directory/'unverified.tar').write_text('unverified pending input')
            payload['assets']['negative_inputs']={'wrong_architecture':{'status':'pending','complete':False}}
            driver.stage_payload(context,payload)
            self.assertFalse(any(str(directory) in row['source'] for row in context['binds']))

    def test_extra_file_in_ro_asset_and_modified_private_helper_fail_before_container_creation(self):
        for change in ('unbound-asset','modified-helper','dependency-link-escape','scope-metadata-drift'):
            with self.subTest(change=change),tempfile.TemporaryDirectory() as directory:
                context,payload=self.fixture(directory)
                if change=='unbound-asset':(Path(payload['folder'])/'outer-auth.env').write_text('must not be mounted')
                elif change=='modified-helper':(Path(context['source'])/driver.API_RELATIVE/'client.ts').write_text('unreviewed helper')
                elif change=='dependency-link-escape':(Path(context['source'])/driver.NODE_RELATIVE/'escape').symlink_to(Path(context['runner_temp']),target_is_directory=True)
                else:
                    api=(Path(context['source'])/driver.API_RELATIVE).resolve()
                    (api.parent/'package.json').write_text('{"type":{"unexpected":"must not enter child"},"type":"module"}')
                with self.assertRaises(ValueError):driver.stage_payload(context,payload)

    def test_only_listed_bounded_public_json_is_copied_back_and_paths_are_rebound(self):
        with tempfile.TemporaryDirectory() as directory:
            context,original=self.fixture(directory);mapped=driver.stage_payload(context,original)
            output=Path(mapped['output']);output.mkdir()
            evidence={'kind':'rainbond-disconnected-runtime-evidence','ready':False,'platform_deployed':False}
            raw_evidence=b'{ "kind": "rainbond-disconnected-runtime-evidence", "ready": false, "platform_deployed": false }\n'
            (output/'runtime-result.json').write_bytes(raw_evidence)
            (output/'unlisted-session.json').write_text('must not be copied')
            result={**evidence,'evidence_paths':[str(output/'runtime-result.json')]}
            (output/'container-result.json').write_text(json.dumps({'kind':'rainbond-container-execution-result','runtime':result}))
            public=driver._copy_public(context,mapped,original,1)
            self.assertEqual(public['evidence_paths'],[str(Path(original['output'])/'runtime-result.json')])
            self.assertEqual({path.name for path in Path(original['output']).iterdir()},{'runtime-result.json','container-result.json'})
            self.assertEqual((Path(original['output'])/'runtime-result.json').read_bytes(),raw_evidence)

    def test_actual_exec_status_cannot_be_replaced_by_a_child_success_claim(self):
        for flag in ('ready','scenario_ready'):
            with self.subTest(flag=flag),tempfile.TemporaryDirectory() as directory:
                context,original=self.fixture(directory);mapped=driver.stage_payload(context,original)
                output=Path(mapped['output']);output.mkdir()
                result={'ready':False,'scenario_ready':False,'evidence_paths':[str(output/'scope.json')],flag:True,'child_exit_code':0}
                (output/'scope.json').write_text('{}')
                (output/'container-result.json').write_text(json.dumps({'kind':'rainbond-container-execution-result','runtime':result}))
                with self.assertRaises(ValueError):driver._copy_public(context,mapped,original,1)
                self.assertFalse(Path(original['output']).exists())
        with tempfile.TemporaryDirectory() as directory:
            context,original=self.fixture(directory);mapped=driver.stage_payload(context,original)
            output=Path(mapped['output']);output.mkdir()
            result={'ready':False,'scenario_ready':True,'evidence_paths':[str(output/'scope.json')],'child_exit_code':91}
            (output/'scope.json').write_text('{}')
            (output/'container-result.json').write_text(json.dumps({'kind':'rainbond-container-execution-result','runtime':result}))
            actual=driver._copy_public(context,mapped,original,0)
            self.assertEqual(actual['child_exit_code'],0)
            stored=json.loads((Path(original['output'])/'container-result.json').read_text())
            self.assertEqual(stored['runtime']['child_exit_code'],0)
            self.assertFalse(actual['ready'])

    def test_inner_cleanup_worker_checks_inode_and_ownership_and_does_not_follow_private_links(self):
        with tempfile.TemporaryDirectory() as directory:
            context,payload=self.fixture(directory);driver.stage_payload(context,payload)
            root=Path(context['inner_root']);(root/'private/outside-link').symlink_to(Path(context['runner_temp'])/'business-private',target_is_directory=True)
            value={'root':str(root),'work':context['work'],'inode':context['inner_inode'],'device':context['inner_device'],
                   'owner':context['owner'],'source_sha':context['expected']['source_commits']['rainbond']}
            wrong={**value,'owner':'foreign'}
            done=subprocess.run([sys.executable,'-c',driver.INNER_CLEANUP_CODE],input=json.dumps(wrong).encode(),capture_output=True)
            self.assertNotEqual(done.returncode,0);self.assertTrue(root.exists())
            done=subprocess.run([sys.executable,'-c',driver.INNER_CLEANUP_CODE],input=json.dumps(value).encode(),capture_output=True)
            self.assertEqual(done.returncode,0);self.assertFalse(root.exists())
            self.assertTrue((Path(context['runner_temp'])/'business-private/outer-auth.env').exists())


if __name__ == '__main__':
    unittest.main()
