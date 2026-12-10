"""Synthetic filesystem/control-plane tests, never a platform rollback receipt."""
from contextlib import closing
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import restore_journey as restore


class SQLiteRestoreTests(unittest.TestCase):
    # capability_id: rainbond.upgrade-validation.sqlite-restore-point
    def test_real_wal_backup_restores_original_schema_rows_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); database = root/'region.sqlite3'; backup = root/'private.sqlite3'
            writer = sqlite3.connect(database)
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('CREATE TABLE fixture(id INTEGER PRIMARY KEY, value TEXT)')
            writer.execute('INSERT INTO fixture VALUES(1,?)', ('original-synthetic-watermark',)); writer.commit()
            database.chmod(0o640)
            point = restore.sqlite_backup(database, backup)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('original-synthetic-watermark', json.dumps(point))
            writer.execute('ALTER TABLE fixture ADD COLUMN upgraded TEXT')
            writer.execute('UPDATE fixture SET value=?', ('candidate-synthetic-value',))
            writer.execute('CREATE TABLE candidate_only(id INTEGER)'); writer.commit(); writer.close()
            measured = restore.sqlite_restore(database, backup, point)
            self.assertEqual(measured['schema_sha256'], point['schema_sha256'])
            self.assertEqual(measured['data_sha256'], point['data_sha256'])
            self.assertEqual(database.stat().st_mode & 0o777, 0o640)
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute('SELECT value FROM fixture').fetchone()[0], 'original-synthetic-watermark')
                self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='candidate_only'").fetchone())
                self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                self.assertEqual(connection.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_changed_backup_symlink_or_unbound_target_is_not_restored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); database = root/'console.sqlite3'; backup = root/'private.sqlite3'
            with closing(sqlite3.connect(database)) as connection: connection.execute('CREATE TABLE fixture(id INTEGER)')
            point = restore.sqlite_backup(database, backup)
            saved = backup.read_bytes(); backup.write_bytes(saved+b'changed')
            with self.assertRaises(restore.Blocked): restore.sqlite_restore(database, backup, point)
            backup.write_bytes(saved)
            linked = root/'linked.sqlite3'; linked.symlink_to(database)
            with self.assertRaises(restore.Blocked): restore.sqlite_restore(linked, backup, point)
            wal = root/'console.sqlite3-wal'; wal.symlink_to(backup)
            with self.assertRaises(restore.Blocked): restore.sqlite_restore(database, backup, point)


class RestoreBoundaryTests(unittest.TestCase):
    # capability_id: rainbond.upgrade-validation.controlled-restore-boundaries
    def test_missing_source_or_scope_cannot_start_control_mutations(self):
        calls = []
        context = {'kc': lambda *args: calls.append(args), 'command': lambda *args, **kw: calls.append(args)}
        result = restore.capture_restore_point(context)
        self.assertFalse(result['captured']); self.assertFalse(result['rollback_passed'])
        self.assertIn('blocked_reason', result); self.assertEqual(calls, [])

    def test_mq_can_never_be_treated_as_operator_or_mutated(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            resource = {'metadata':{'name':'rbd-mq','uid':'original-mq','resourceVersion':'1'},'spec':{'replicas':1}}
            def kc(*args): calls.append(args); return json.dumps(resource)
            with self.assertRaises(restore.Blocked):
                restore._patch_spec({'kc':kc},'deployment','rbd-mq',{'uid':'original-mq','operator_name':'rbd-mq'},{'replicas':0},Path(directory).resolve())
            self.assertEqual(calls,[])
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            operator = fixture.resources.pop(('deployment','rainbond-operator'))
            operator['metadata']['name'] = 'rbd-mq'; fixture.resources['deployment','rbd-mq'] = operator
            with self.assertRaises(restore.Blocked): restore._operator(fixture.context)
            self.assertEqual(fixture.patches,[])

    def test_known_events_terminal_never_implies_unknown_queue_zero(self):
        work = {'kind': 'rainbond-known-harness-work', 'scope_owner': 'rbacc1a1-test',
                'submissions_blocked': True, 'actor_writes_blocked': True,
                'requests': [{'service_id': 'synthetic-service', 'event_id': 'synthetic-event', 'status': 'success'}],
                'jobs': [{'uid': 'synthetic-build', 'status': 'Succeeded'}], 'all_known_requests_terminal': True}
        restore.check_known_work(work, 'rbacc1a1-test', blocked=True)
        for field, value in [('queue_empty', True), ('legacy_queued_request_count', 0), ('unknown_queue_empty', True),
                             ('all_known_requests_terminal', False), ('actor_writes_blocked', False)]:
            bad = copy.deepcopy(work); bad[field] = value
            with self.subTest(field=field), self.assertRaises(restore.Blocked):
                restore.check_known_work(bad, 'rbacc1a1-test', blocked=True)
        for key in ('requests', 'jobs'):
            bad = copy.deepcopy(work); bad[key][0]['status'] = 'running'
            with self.subTest(key=key), self.assertRaises(restore.Blocked):
                restore.check_known_work(bad, 'rbacc1a1-test', blocked=True)


class FakeInner:
    """Explicit control-plane boundary fixture plus real private SQLite files."""
    def __init__(self, directory):
        self.root = Path(directory).resolve(); self.private = self.root/'private'; self.private.mkdir(mode=0o700)
        self.output = self.root/'evidence'; self.output.mkdir()
        self.folder = self.root/'baseline'; (self.folder/'offline-packages').mkdir(parents=True)
        self.chart = self.folder/'offline-packages/rainbond.tgz'; self.chart.write_bytes(b'authored-unit-chart-not-a-published-package')
        self.values = self.private/'original-values.json'; self.values.write_text('{"Cluster":{"installVersion":"v6.12.0-release"}}'); self.values.chmod(0o600)
        self.config = self.private/'kubeconfig'; self.config.write_text('clusters:\n- cluster:\n    server: https://127.0.0.1:6443\n'); self.config.chmod(0o600)
        self.resources, self.patches, self.commands = {}, [], []
        self.blocked = False; self.ignore_resume = False; self.rewrite_mq = False; self.operator_unready = False
        self.owner = 'rbacc123a1-'+('a'*12); self.mq_cid = 'containerd://original-mq-process'
        self.old, self.candidate = {}, {}
        images = {}
        for number,(name,(kind,role)) in enumerate(restore.UPDATED.items(),1):
            old = 'inside/'+role+':v6.12.0-release'; digest = 'sha256:'+str(number)*64
            self.old[role] = digest; self.candidate[role] = 'sha256:'+'e'*64
            images[old] = {'index_digest':digest,'manifest_digest':digest,'config_digest':digest}
            env = [{'name':'DB_TYPE','value':'sqlite3'}] if name == 'rbd-app-ui' else []
            mount = '/db' if name == 'rbd-api' else '/app/data'
            host = self.root/name; host.mkdir()
            container = {'name':name,'image':old,'env':env,'volumeMounts':[{'name':'database','mountPath':mount}]}
            if name == 'rbd-api': container['args'] = ['--db-type=sqlite']
            template = {'metadata':{'labels':{'name':name}},'spec':{'containers':[container],
                'volumes':[{'name':'database','hostPath':{'path':str(host)}}]}}
            spec = {'selector':{'matchLabels':{'name':name}},'template':template}
            if name == 'rbd-chaos':
                grdata = self.root/'chaos-grdata'; grdata.mkdir()
                spec['template']['spec']['containers'][0]['volumeMounts'].append({'name':'grdata','mountPath':'/grdata'})
                spec['template']['spec']['volumes'].append({'name':'grdata','hostPath':{'path':str(grdata)}})
            if kind == 'deployment': spec['replicas'] = 1
            self.resources[kind,name] = self.resource(name,spec)
            self.resources['rbdcomponent',name] = self.resource(name,{'image':old})
            if name in ('rbd-api','rbd-app-ui'):
                database = host/('region.sqlite3' if name == 'rbd-api' else 'db.sqlite3')
                with closing(sqlite3.connect(database)) as connection:
                    connection.execute('CREATE TABLE fixture(id INTEGER PRIMARY KEY,value TEXT)')
                    connection.execute('INSERT INTO fixture VALUES(1,?)',('baseline-synthetic-watermark',)); connection.commit()
        self.resources['deployment','rainbond-operator'] = self.resource('rainbond-operator',{
            'replicas':1,'selector':{'matchLabels':{'name':'rainbond-operator'}},
            'template':{'spec':{'containers':[{'name':'rainbond-operator','image':'inside/rainbond-operator:v6.12.0-release'}]}}})
        images['inside/rainbond-operator:v6.12.0-release'] = {key:'sha256:'+'9'*64 for key in ('index_digest','manifest_digest','config_digest')}
        chart_sha = restore.file_sha(self.chart)
        self.lock = {'schema_version':1,'kind':'rainbond-historical-offline-baseline','complete':True,
            'native_image_provenance_verified':True,'release':restore.VERSION,'core_commit':restore.BASELINE,
            'architectures':{'arm64':{'files':[{'name':'offline-packages/rainbond.tgz','sha256':chart_sha}],
                                     'platform_archive':{'images':images}}}}
        self.lock_raw = json.dumps(self.lock).encode()
        sums = self.folder/'SHA256SUMS'; sums.write_text(chart_sha+'  offline-packages/rainbond.tgz\n')
        namespaces = {key:key+':['+str(1000+index)+']' for index,key in enumerate(('net','pid','mnt','cgroup'))}
        ownership = {'schema_version':1,'kind':'rainbond-controlled612-isolation','source':'owned-driver-inspection',
                     'container_id':'a'*64,'network_id':'b'*64,'internal_network':True,'published_ports':[],'actor_container_ids':['a'*64],
                     'run_id':123,'run_attempt':1,'owner':self.owner,'rbd_system_uid':'ns-owned','cluster_uid':'system-owned','namespace_uid':'ns-owned','kube_system_uid':'system-owned',
                     'inner_namespaces':namespaces,'outer_namespaces':{key:key+':['+str(2000+index)+']' for index,key in enumerate(namespaces)}}
        self.facts = {'system':'Linux','uid':0,'container':True,'architecture':'arm64','namespaces':namespaces}
        self.context = {'owner':self.owner,'architecture':'arm64','environment':{'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond',
            'GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_REF':'refs/heads/main','GITHUB_WORKFLOW_REF':'goodrain/rainbond/.github/workflows/release-613-acceptance.yml@refs/heads/main','GITHUB_SHA':'1'*40,'GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'1','RUNNER_TEMP':str(self.root)},
            'ownership':ownership,'private_root':str(self.private),'output':str(self.output),'kubeconfig':str(self.config),
            'materials':{'baseline_folder':str(self.folder),'baseline_sums_sha256':restore.file_sha(sums)},
            'baseline_lock':{'value':self.lock,'sha256':restore.sha(self.lock_raw),'reference':{'sha256':restore.sha(self.lock_raw)}},
            'original_chart':{'path':str(self.chart),'sha256':chart_sha},
            'original_values':{'path':str(self.values),'sha256':restore.file_sha(self.values)},
            'expected':{'source_commits':{'rainbond':'1'*40},'platform_images':{role:{'image':'inside/'+role+':v6.13.0-release@'+digest,
                'children':{'arm64':'inside/'+role+':v6.13.0-release@'+digest},'configs':{'arm64':digest}} for role,digest in self.candidate.items()}},
            'kc':self.kc,'command':self.command,'set_harness_writes':self.gate,'known_work_observer':self.work,
            'app_observer':self.app,'registry_observer':self.registry,'control_timeout':.02,'settle_seconds':0}

    def resource(self,name,spec):
        return {'metadata':{'name':name,'uid':name+'-uid','resourceVersion':'1','generation':1},
                'spec':copy.deepcopy(spec),'status':{'observedGeneration':1}}

    def gate(self, blocked, owner):
        self.blocked = blocked
        return {'blocked':blocked,'owner':owner}

    def work(self):
        return {'kind':'rainbond-known-harness-work','scope_owner':self.owner,'submissions_blocked':True,
            'actor_writes_blocked':self.blocked,'all_known_requests_terminal':True,
            'requests':[{'event_id':'actual-fixture-event','service_id':'original-service','status':'success'}],
            'jobs':[{'uid':'observed-terminal-build','status':'Succeeded'}]}

    def app(self):
        return {'service_id':'original-service','service_alias':'original-app','namespace':'synthetic-app','pvc_uid':'original-app-pvc',
                'data_sha256':'a'*64,'http_marker_sha256':'b'*64,'pod_uid':'original-app-pod','actual_deploy_version':'original-version'}

    def registry(self):
        return {'http_status':200,'service_uid':'hub-service','endpoint_sha256':'c'*64,'manifest_verified':True,'manifest_digest':'sha256:'+'d'*64}

    def command(self, argv, **kwargs):
        self.commands.append([str(part) for part in argv])
        if argv[0] == 'git': return b'1'*40 if 'rev-parse' in argv else self.lock_raw
        if argv[:3] == ['helm','get','values']: return self.values.read_bytes()
        if argv[:2] == ['helm','template']:
            return json.dumps({'kind':'List','items':[{'kind':'RbdComponent','metadata':{'name':name},'spec':{'image':'inside/'+role+':v6.12.0-release'}} for name,(_,role) in restore.UPDATED.items()]}).encode()
        raise AssertionError('unexpected synthetic private command')

    def pods(self, name):
        kind = restore.UPDATED.get(name,('deployment',None))[0]
        workload = self.resources[kind,name]
        if workload['spec'].get('replicas',1) == 0 or restore.STOP_LABEL in workload['spec']['template']['spec'].get('nodeSelector',{}): return []
        if self.ignore_resume and self.patches and name == 'rbd-worker': return []
        container = workload['spec']['template']['spec']['containers'][0]
        role = restore.UPDATED.get(name,(None,'rainbond-operator'))[1]
        digest = self.candidate.get(role,'sha256:'+'9'*64) if ':v6.13' in container['image'] else self.old.get(role,'sha256:'+'9'*64)
        return [{'metadata':{'name':name+'-pod','uid':name+'-pod-'+str(workload['metadata']['generation']),
            'ownerReferences':[{'kind':'DaemonSet' if kind == 'daemonset' else 'ReplicaSet','uid':workload['metadata']['uid'] if kind == 'daemonset' else name+'-rs','controller':True}]},
            'spec':{**copy.deepcopy(workload['spec']['template']['spec']),'nodeName':'native-1'},
            'status':{'phase':'Running','containerStatuses':[{'name':container['name'],'imageID':'containerd://'+digest,'ready':not (self.operator_unready and name == 'rainbond-operator')}]}}]

    def kc(self,*args):
        if 'patch' in args:
            kind,name = args[args.index('patch')+1:args.index('patch')+3]
            patch = json.loads(Path(next(part.split('=',1)[1] for part in args if part.startswith('--patch-file='))).read_text())
            resource = self.resources[kind,name]
            assert patch[0]['value'] == resource['metadata']['uid']
            assert patch[1]['value'] == resource['metadata']['resourceVersion']
            self.patches.append((kind,name)); resource['spec'] = copy.deepcopy(patch[2]['value'])
            resource['metadata']['generation'] += 1; resource['metadata']['resourceVersion'] = str(resource['metadata']['generation'])
            resource['status']['observedGeneration'] = resource['metadata']['generation']
            if self.rewrite_mq and name == 'rainbond-operator' and resource['spec'].get('replicas') == 1: self.mq_cid = 'containerd://unexpected-mq-process'
            return json.dumps(resource)
        index = args.index('get'); kind = args[index+1]; name = args[index+2] if len(args)>index+2 and not args[index+2].startswith('-') else None
        if kind == 'namespace': return json.dumps({'metadata':{'name':name,'uid':'ns-owned' if name == 'rbd-system' else 'system-owned'}})
        if kind == 'nodes': return json.dumps({'items':[{'metadata':{'name':'native-1','labels':{}},'status':{'nodeInfo':{'architecture':'arm64'}}}]})
        if kind == 'jobs': return '{"items":[]}'
        if kind == 'deployments': return json.dumps({'items':[row for (k,_),row in self.resources.items() if k == 'deployment']})
        if kind == 'service': return json.dumps({'metadata':{'name':'rbd-hub','uid':'hub-service'}})
        if kind == 'rbdcomponent' and name == 'rbd-mq': return json.dumps(self.resource('rbd-mq',{'image':'inside/rbd-mq:v6.12.0-release'}))
        if kind == 'deployment' and name == 'rbd-mq': return json.dumps(self.resource('rbd-mq',{'template':{'spec':{'containers':[{'name':'rbd-mq','image':'inside/rbd-mq:v6.12.0-release'}]}}}))
        if kind == 'replicasets': return json.dumps({'items':[{'metadata':{'name':'mq-rs','uid':'mq-rs','ownerReferences':[{'kind':'Deployment','uid':'rbd-mq-uid','controller':True}]}},
            *[{'metadata':{'name':name+'-rs','uid':name+'-rs','ownerReferences':[{'kind':'Deployment','uid':row['metadata']['uid'],'controller':True}]}} for (k,name),row in self.resources.items() if k == 'deployment']]})
        if kind == 'pods':
            if '-l' in args: return json.dumps({'items':self.pods(args[args.index('-l')+1].split('=')[1])})
            return json.dumps({'items':[{'metadata':{'name':'mq-pod','uid':'original-mq-pod','ownerReferences':[{'kind':'ReplicaSet','uid':'mq-rs','controller':True}]},
                'spec':{'nodeName':'native-1','containers':[{'name':'rbd-mq','image':'inside/rbd-mq:v6.12.0-release'}]},
                'status':{'phase':'Running','containerStatuses':[{'name':'rbd-mq','containerID':self.mq_cid,'imageID':'inside/rbd-mq@sha256:'+'8'*64,
                    'ready':True,'restartCount':0,'state':{'running':{'startedAt':'2026-12-01T00:00:00Z'}}}]}}]})
        return json.dumps(self.resources[kind,name])

    def upgrade(self):
        for name,(kind,role) in restore.UPDATED.items():
            self.resources['rbdcomponent',name]['spec']['image'] = 'inside/'+role+':v6.13.0-release'
            self.resources[kind,name]['spec']['template']['spec']['containers'][0]['image'] = 'inside/'+role+':v6.13.0-release'
        for directory in ('rbd-api','rbd-app-ui'):
            file = self.root/directory/('region.sqlite3' if directory == 'rbd-api' else 'db.sqlite3')
            with closing(sqlite3.connect(file)) as connection:
                connection.execute('CREATE TABLE candidate_only(id INTEGER)')
                connection.execute('UPDATE fixture SET value=?',('candidate-data',)); connection.commit()


class ControlledJourneyTests(unittest.TestCase):
    # capability_id: rainbond.upgrade-validation.controlled-four-database-rollback
    def test_real_sqlite_restore_with_control_boundary_preserves_app_and_mq(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            with patch.object(restore,'_host_facts',return_value=fixture.facts):
                point = restore.capture_restore_point(fixture.context)
                self.assertIsInstance(point,restore.PrivateRestorePoint)
                self.assertFalse(fixture.blocked)
                with self.assertRaises(TypeError): json.dumps(point)
                fixture.upgrade()
                result = restore.restore_and_verify(fixture.context,point)
            self.assertTrue(result['rollback_passed']); self.assertFalse(result['helm_release_metadata_restored'])
            self.assertEqual(result['scope'],'controlled-four-components-and-databases')
            self.assertTrue(result['mq_retention']['same_original_processes']); self.assertTrue(fixture.blocked)
            self.assertFalse(any(name == 'rbd-mq' for _,name in fixture.patches))
            self.assertFalse(any(command[:2] in (['helm','rollback'],['helm','upgrade']) for command in fixture.commands))
            for role in ('rbd-api','rbd-app-ui'):
                file = fixture.root/role/('region.sqlite3' if role == 'rbd-api' else 'db.sqlite3')
                with closing(sqlite3.connect(file)) as connection:
                    self.assertEqual(connection.execute('SELECT value FROM fixture').fetchone()[0],'baseline-synthetic-watermark')
                    self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='candidate_only'").fetchone())

    def test_original_marker_and_private_artifacts_are_bound_to_the_observed_point(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            marker = fixture.root/'chaos-grdata/cnb/BP_DEPENDENCY_MIRROR'; marker.parent.mkdir()
            marker.write_bytes(b'file://observed-original-cnb')
            with patch.object(restore,'_host_facts',return_value=fixture.facts):
                point = restore.capture_restore_point(fixture.context); self.assertIsInstance(point,restore.PrivateRestorePoint)
                fixture.upgrade(); marker.write_bytes(b'file://candidate-cnb')
                result = restore.restore_and_verify(fixture.context,point)
            self.assertTrue(result['rollback_passed']); self.assertEqual(marker.read_bytes(),b'file://observed-original-cnb')
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            with patch.object(restore,'_host_facts',return_value=fixture.facts):
                point = restore.capture_restore_point(fixture.context); fixture.upgrade(); before = len(fixture.patches)
                (point.directory/'original-values.json').write_text('{}')
                result = restore.restore_and_verify(fixture.context,point)
            self.assertFalse(result['rollback_passed']); self.assertEqual(len(fixture.patches),before)

    def test_failed_database_restore_does_not_reopen_writers_on_partial_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            with patch.object(restore,'_host_facts',return_value=fixture.facts):
                point = restore.capture_restore_point(fixture.context); fixture.upgrade()
                backup = point.directory/'console.sqlite3'; backup.write_bytes(backup.read_bytes()+b'changed')
                result = restore.restore_and_verify(fixture.context,point)
            self.assertFalse(result['rollback_passed']); self.assertTrue(result['manual_recovery_required']); self.assertTrue(fixture.blocked)
            for name,(kind,_) in restore.UPDATED.items(): self.assertEqual(fixture.pods(name),[])
            self.assertEqual(fixture.pods('rainbond-operator'),[])

    def test_evidence_symlink_cannot_alias_private_values_sql_or_restore_points(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            fixture.output.rmdir(); fixture.output.symlink_to(fixture.private, target_is_directory=True)
            with patch.object(restore,'_host_facts',return_value=fixture.facts), self.assertRaises(restore.Blocked):
                restore._guard(fixture.context)
            self.assertEqual(fixture.patches,[])

    def test_capture_gate_failure_restores_original_gate_without_control_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            original = fixture.kc
            def busy(*args):
                if 'jobs' in args: return '{"items":[{"status":{"active":1}}]}'
                return original(*args)
            fixture.context['kc'] = busy
            with patch.object(restore,'_host_facts',return_value=fixture.facts): result = restore.capture_restore_point(fixture.context)
            self.assertFalse(result['captured']); self.assertFalse(fixture.blocked); self.assertEqual(fixture.patches,[])

    def test_source_sha_and_original_namespace_cannot_be_relabelled(self):
        for changed in ('source','namespace','attempt','owner-prefix','published'):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                fixture = FakeInner(directory)
                if changed == 'source': fixture.context['environment']['GITHUB_SHA'] = '2'*40
                elif changed == 'namespace': fixture.context['ownership']['namespace_uid'] = 'another-cluster'
                elif changed == 'attempt': fixture.context['ownership']['run_attempt'] = 10
                elif changed == 'owner-prefix':
                    fixture.owner = 'rbacc123a10-'+('a'*12)
                    fixture.context['owner'] = fixture.context['ownership']['owner'] = fixture.owner
                else: fixture.context['ownership']['published_ports'] = [6443]
                with patch.object(restore,'_host_facts',return_value=fixture.facts): result = restore.capture_restore_point(fixture.context)
                self.assertFalse(result['captured']); self.assertEqual(fixture.patches,[])

    def test_unverified_source_mq_restart_or_writers_not_resumed_cannot_be_green(self):
        for changed in ('source','mq','writer','operator','same-images'):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                fixture = FakeInner(directory)
                if changed == 'source': fixture.context['baseline_lock']['sha256'] = '0'*64
                with patch.object(restore,'_host_facts',return_value=fixture.facts):
                    point = restore.capture_restore_point(fixture.context)
                    if changed == 'source':
                        self.assertFalse(point['captured']); self.assertEqual(fixture.patches,[]); continue
                    self.assertIsInstance(point,restore.PrivateRestorePoint)
                    if changed != 'same-images': fixture.upgrade()
                    if changed == 'mq': fixture.rewrite_mq = True
                    if changed == 'writer': fixture.ignore_resume = True
                    if changed == 'operator': fixture.operator_unready = True
                    result = restore.restore_and_verify(fixture.context,point)
                self.assertFalse(result['rollback_passed'])


class PersistentDatabaseBindingTests(unittest.TestCase):
    # capability_id: rainbond.upgrade-validation.restore-database-bindings
    def test_actual_pvc_pv_subpath_binding_rejects_foreign_claim_or_link(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); (root/'data').mkdir(); database = root/'data/db.sqlite3'
            with closing(sqlite3.connect(database)) as connection: connection.execute('CREATE TABLE fixture(id INTEGER)')
            documents = {
                'pvc': {'metadata':{'uid':'owned-claim'},'spec':{'volumeName':'owned-volume'},'status':{'phase':'Bound'}},
                'pv': {'metadata':{'name':'owned-volume','uid':'owned-volume-uid'},'spec':{'claimRef':{'uid':'owned-claim'},'local':{'path':str(root)}}}}
            context = {'kc':lambda *args:json.dumps(documents[args[args.index('get')+1]])}
            container = {'volumeMounts':[{'name':'database','mountPath':'/app/data','subPath':'data'}]}
            pod = {'spec':{'volumes':[{'name':'database','persistentVolumeClaim':{'claimName':'original'}}]}}
            binding = restore._bound_path(context,pod,container,'/app/data/db.sqlite3')
            self.assertEqual(binding['path'],str(database)); self.assertEqual(binding['pvc_uid'],'owned-claim')
            restore._validate_binding(context,binding)
            documents['pv']['spec']['claimRef']['uid'] = 'foreign-claim'
            with self.assertRaises(restore.Blocked): restore._validate_binding(context,binding)
            with self.assertRaises(restore.Blocked): restore._bound_path(context,pod,container,'/app/data/db.sqlite3')

    def test_envfrom_database_mode_cannot_select_a_residual_sqlite_file(self):
        for source in ('configMapRef', 'secretRef'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                fixture = FakeInner(directory)
                console = fixture.resources['deployment','rbd-app-ui']['spec']['template']['spec']['containers'][0]
                console['env'] = []
                console['envFrom'] = [{source: {'name': 'synthetic-runtime-db-mode'}}]
                self.assertTrue((fixture.root/'rbd-app-ui/db.sqlite3').is_file())
                controls = {name: fixture.resources[kind,name] for name,(kind,_) in restore.UPDATED.items()}
                with self.assertRaisesRegex(restore.Blocked, 'database-environment-source-unresolved'):
                    restore._databases(fixture.context, controls, fixture.private, capture=True)
                self.assertFalse(any('printenv' in call for call in fixture.commands))
                self.assertFalse((fixture.private/'console.sqlite3').exists())

    def test_dependent_directory_cannot_select_an_unexpanded_residual_sqlite_file(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            console = fixture.resources['deployment','rbd-app-ui']['spec']['template']['spec']['containers'][0]
            console['env'] = [{'name': 'STORE', 'value': 'effective-store'}, {'name': 'DB_TYPE', 'value': 'sqlite3'},
                              {'name': 'DATA_DIR', 'value': '/app/data/$(STORE)'}]
            for name, marker in (('effective-store', 'effective-runtime-data'), ('$(STORE)', 'unexpanded-residual-data')):
                folder = fixture.root/'rbd-app-ui'/name; folder.mkdir()
                with closing(sqlite3.connect(folder/'db.sqlite3')) as connection:
                    connection.execute('CREATE TABLE fixture(value TEXT)')
                    connection.execute('INSERT INTO fixture VALUES(?)', (marker,)); connection.commit()
            self.assertTrue((fixture.root/'rbd-app-ui/effective-store/db.sqlite3').is_file())
            self.assertTrue((fixture.root/'rbd-app-ui/$(STORE)/db.sqlite3').is_file())
            controls = {name: fixture.resources[kind,name] for name,(kind,_) in restore.UPDATED.items()}
            with self.assertRaisesRegex(restore.Blocked, 'database-environment-reference-unresolved'):
                restore._databases(fixture.context, controls, fixture.private, capture=True)
            self.assertFalse(any('printenv' in call for call in fixture.commands))
            self.assertFalse((fixture.private/'console.sqlite3').exists())

    def test_database_references_are_rejected_without_host_or_shell_expansion(self):
        values = ('/app/data/$(STORE)', '/app/data/${STORE}', '/app/data/$STORE', '/app/data/$1',
                  '/app/data/$$', '/app/data/$?', '/app/data/$((1+1))', '/app/data/$$(STORE)',
                  '/app/data/`printf store`', '/app/data/${STORE:-fallback}')
        for value in values:
            with self.subTest(value=value):
                commands = []
                context = {'command': lambda *args, **kwargs: commands.append(args)}
                container = {'env': [{'name': 'DATA_DIR', 'value': value}]}
                with patch.dict(restore.os.environ, {'STORE': 'host-value-must-not-select-database'}):
                    with self.assertRaisesRegex(restore.Blocked, 'database-environment-reference-unresolved') as error:
                        restore._env(context, {}, container, 'DATA_DIR', '/app/data')
                self.assertEqual(commands, [])
                self.assertNotIn(value, str(error.exception))
                self.assertNotIn('host-value', str(error.exception))

    def test_literal_cli_and_environment_remain_supported_and_effective_reference_is_not_guessed(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            api = fixture.resources['deployment','rbd-api']['spec']['template']['spec']['containers'][0]
            api['env'] = [{'name': 'DB_TYPE', 'value': '$(UNRESOLVED_MODE)'}]
            console = fixture.resources['deployment','rbd-app-ui']['spec']['template']['spec']['containers'][0]
            console['env'].append({'name': 'DATA_DIR', 'value': '/app/data'})
            controls = {name: fixture.resources[kind,name] for name,(kind,_) in restore.UPDATED.items()}
            rows = restore._databases(fixture.context, controls, fixture.private, capture=True)
            self.assertEqual([(row['slot'], row['type']) for row in rows], [('region', 'sqlite'), ('console', 'sqlite')])
        container = {'name': 'console', 'env': [{'name': 'DATA_DIR', 'valueFrom': {
            'configMapKeyRef': {'name': 'synthetic-directory', 'key': 'DATA_DIR'}}}]}
        for actual in ('/app/data/literal-store', '/app/data/$(UNKNOWN)'):
            context = {'kubeconfig': '/private/config', 'command': lambda *args, **kwargs: actual.encode()}
            if '$' in actual:
                with self.assertRaisesRegex(restore.Blocked, 'database-environment-reference-unresolved'):
                    restore._env(context, {'metadata': {'name': 'console'}}, container, 'DATA_DIR')
            else:
                self.assertEqual(restore._env(context, {'metadata': {'name': 'console'}}, container, 'DATA_DIR'), actual)

    def test_unknown_envfrom_never_supplies_defaults_for_any_database_key(self):
        for source in ('configMapRef', 'secretRef'):
            for key in ('DB_TYPE', 'DATA_DIR', 'MYSQL_HOST', 'MYSQL_DB', 'REGION_DSN'):
                with self.subTest(source=source,key=key):
                    commands = []
                    context = {'command': lambda *args, **kwargs: commands.append(args)}
                    container = {'env': [], 'envFrom': [{source: {'name': 'synthetic-private-source'}}]}
                    with self.assertRaisesRegex(restore.Blocked, 'database-environment-source-unresolved') as error:
                        restore._env(context, {'metadata': {'name': 'console'}}, container, key, 'fallback')
                    self.assertNotIn('synthetic-private-source', str(error.exception))
                    self.assertEqual(commands, [])

    def test_explicit_cli_and_literal_environment_override_envfrom_without_reading_it(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            api = fixture.resources['deployment','rbd-api']['spec']['template']['spec']['containers'][0]
            console = fixture.resources['deployment','rbd-app-ui']['spec']['template']['spec']['containers'][0]
            api['envFrom'] = [{'secretRef': {'name': 'synthetic-irrelevant-runtime-source'}}]
            console['envFrom'] = [{'configMapRef': {'name': 'synthetic-overridden-runtime-source'}}]
            console['env'].append({'name': 'DATA_DIR', 'value': '/app/data'})
            controls = {name: fixture.resources[kind,name] for name,(kind,_) in restore.UPDATED.items()}
            rows = restore._databases(fixture.context, controls, fixture.private, capture=True)
            self.assertEqual([(row['slot'], row['type']) for row in rows], [('region', 'sqlite'), ('console', 'sqlite')])
            self.assertFalse(any('printenv' in call for call in fixture.commands))

    def test_empty_envfrom_keeps_known_defaults_and_explicit_valuefrom_stays_targeted(self):
        for envfrom in (None, []):
            self.assertEqual(restore._env({}, {}, {'env': [], 'envFrom': envfrom}, 'DB_TYPE', 'sqlite3'), 'sqlite3')
        calls = []
        def command(argv, **kwargs):
            calls.append(argv)
            return b'mysql\n'
        container = {'name': 'console', 'env': [{'name': 'DB_TYPE', 'valueFrom': {'configMapKeyRef': {'name': 'synthetic-mode', 'key': 'DB_TYPE'}}}],
                     'envFrom': [{'secretRef': {'name': 'synthetic-overridden-source'}}]}
        value = restore._env({'kubeconfig': '/private/inner/config', 'command': command},
                             {'metadata': {'name': 'console-pod'}}, container, 'DB_TYPE', 'sqlite3')
        self.assertEqual(value, 'mysql')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-2:], ['printenv', 'DB_TYPE'])

    def test_invalid_environment_sources_and_ambiguous_explicit_values_are_rejected(self):
        for envfrom in ({}, 'unknown', 1):
            with self.subTest(envfrom=envfrom), self.assertRaisesRegex(restore.Blocked, 'database-environment-source-unresolved'):
                restore._env({}, {}, {'envFrom': envfrom}, 'DB_TYPE', 'sqlite3')
        with self.assertRaisesRegex(restore.Blocked, 'ambiguous-database-environment'):
            restore._env({}, {}, {'env': [{'name': 'DB_TYPE', 'value': 'sqlite3'}, {'name': 'DB_TYPE', 'value': 'mysql'}]}, 'DB_TYPE')

    def test_mysql_discovery_uses_actual_service_pod_and_official_image_without_exporting_dsn(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = FakeInner(directory)
            api = fixture.resources['deployment','rbd-api']['spec']['template']['spec']['containers'][0]
            api['args'] = ['--db-type=mysql','--mysql=root:$DB_PASSWORD@tcp(rbd-db:3306)/region']
            api['envFrom'] = [{'secretRef': {'name': 'synthetic-overridden-api-source'}}]
            console = fixture.resources['deployment','rbd-app-ui']['spec']['template']['spec']['containers'][0]
            console['env'] = [{'name':'DB_TYPE','value':'mysql'},{'name':'MYSQL_HOST','value':'rbd-db'},{'name':'MYSQL_DB','value':'console'}]
            console['envFrom'] = [{'configMapRef': {'name': 'synthetic-overridden-console-source'}}]
            database = {'metadata':{'name':'rbd-db-0','uid':'original-db-pod'},'spec':{'nodeName':'native-1',
                'containers':[{'name':'mysql','image':'inside/rbd-db:8.0.19'}]},
                'status':{'containerStatuses':[{'name':'mysql','containerID':'containerd://original-mysql',
                    'imageID':'containerd://sha256:'+'a'*64,'ready':True}]}}
            original = fixture.kc
            def kc(*args):
                if 'endpoints' in args: return json.dumps({'subsets':[{'ports':[{'port':3306}],
                    'addresses':[{'targetRef':{'kind':'Pod','name':'rbd-db-0','uid':'original-db-pod'}}]}]})
                if 'pod' in args: return json.dumps(database)
                return original(*args)
            fixture.context['kc'] = kc
            controls = {name:fixture.resources[kind,name] for name,(kind,_) in restore.UPDATED.items()}
            graph = {'inside/rbd-db:8.0.19':{key:'sha256:'+'a'*64 for key in ('index_digest','manifest_digest','config_digest')}}
            result = restore._databases(fixture.context,controls,fixture.private,capture=True,graph=graph)
            self.assertEqual([row['database'] for row in result],['region','console'])
            self.assertNotIn('$DB_PASSWORD',json.dumps(result))
            database['metadata']['uid'] = 'another-database'
            with self.assertRaises(restore.Blocked): restore._databases(fixture.context,controls,fixture.private,capture=True,graph=graph)

    def test_mysql_dump_restore_uses_private_defaults_and_stdin_not_secret_or_sql_argv(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve(); backup = root/'region.sql'
            calls = []
            pod = {'metadata':{'uid':'database-pod'},'status':{'containerStatuses':[{'name':'mysql','containerID':'containerd://database-process','imageID':'containerd://sha256:'+'a'*64,'ready':True}]}}
            data = b'DROP DATABASE IF EXISTS `region`; CREATE DATABASE `region`; /* synthetic-private-row */'
            def command(argv, **kwargs):
                calls.append((argv,kwargs.get('input_data')))
                if 'mysqldump' in argv: return data
                if any('SELECT DISTINCT ENGINE' in part for part in argv): return b'InnoDB'
                return b''
            context = {'kubeconfig':'/private/inner/kubeconfig','command':command,'kc':lambda *args:json.dumps(pod)}
            database = {'pod':'database-original','pod_uid':'database-pod','container':'mysql','container_id':'containerd://database-process',
                        'image_id':'sha256:'+'a'*64,'database':'region','backup':str(backup)}
            database['point'] = restore._mysql_dump(context,database,backup)
            result = restore._mysql_restore(context,database)
            self.assertEqual(result['schema_data_sha256'],restore.sha(data))
            self.assertEqual(backup.stat().st_mode & 0o777,0o600)
            self.assertTrue(any(payload == data for _,payload in calls))
            argv = json.dumps([args for args,_ in calls])
            self.assertNotIn('synthetic-private-row',argv)
            self.assertTrue(any('rm' in args for args,_ in calls))
            self.assertTrue(all('--add-drop-database' in args for args,_ in calls if 'mysqldump' in args))
            for args,_ in calls:
                remote = args[args.index('--')+1:]
                if 'mysql' in remote or 'mysqldump' in remote:
                    self.assertIn('--protocol=TCP',args); self.assertIn('--host=127.0.0.1',args); self.assertIn('--port=3306',args)
                    self.assertTrue(any(part.startswith('--defaults-file=') for part in args))
                    self.assertFalse(any(part.startswith('--defaults-extra-file=') for part in args))
                    self.assertIn('MYSQL_TEST_LOGIN_FILE=/dev/null',args)
            pod['status']['containerStatuses'][0]['containerID'] = 'containerd://restarted-database'
            with self.assertRaises(restore.Blocked): restore._mysql_argv(context,database,'mysql')

    def test_mysql_nontransactional_schema_or_changed_backup_is_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            pod = {'metadata':{'uid':'db'},'status':{'containerStatuses':[{'name':'mysql','containerID':'containerd://db','imageID':'containerd://sha256:'+'a'*64,'ready':True}]}}
            database = {'pod':'db','pod_uid':'db','container':'mysql','container_id':'containerd://db','image_id':'sha256:'+'a'*64,
                        'database':'region','backup':str(root/'region.sql')}
            context = {'kubeconfig':'/private/kubeconfig','kc':lambda *args:json.dumps(pod),
                       'command':lambda args,**kw:b'MyISAM' if any('SELECT DISTINCT ENGINE' in part for part in args) else b''}
            with self.assertRaises(restore.Blocked): restore._mysql_dump(context,database,root/'region.sql')


if __name__ == '__main__':
    unittest.main()
