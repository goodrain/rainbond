"""Owned-inner four-component/database restore, never a Helm/MQ rollback.

Raw values, specs, SQL and restore files stay in this run's private directory.
Public results contain hashes and measured state only. Unknown layouts fail closed.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import secrets
import shlex
import sqlite3
import stat
import subprocess
import time
from urllib.parse import quote, urlsplit

import mq_retention

ROOT = Path(__file__).resolve().parents[2]
KUBECTL = '/var/lib/rancher/rke2/bin/kubectl'
BASELINE = 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c'
VERSION = 'v6.12.0-release'
NAMESPACE = 'rbd-system'
UPDATED = {'rbd-api': ('deployment', 'rbd-api'), 'rbd-chaos': ('daemonset', 'rbd-chaos'),
           'rbd-worker': ('deployment', 'rbd-worker'), 'rbd-app-ui': ('deployment', 'rainbond')}
MQ_SCOPE = 'controlled-four-components-and-databases-restore'
MAX_PRIVATE = 64 * 1024**2
STOP_LABEL = 'rainbond.io/acceptance-restore-stop'


class Blocked(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def need(value, code):
    if not value: raise Blocked(code)


def sha(value): return hashlib.sha256(value).hexdigest()
def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
def file_sha(path):
    checksum = hashlib.sha256()
    with Path(path).open('rb') as source:
        for data in iter(lambda: source.read(1024**2), b''): checksum.update(data)
    return checksum.hexdigest()


def independent(path, *, directory=False):
    path = Path(path).absolute()
    need('..' not in path.parts and not any(part.is_symlink() for part in (path, *path.parents)), 'linked-private-or-database-path')
    need(path.is_dir() if directory else path.is_file(), 'private-or-database-path-missing')
    if not directory: need(path.stat().st_nlink == 1 and stat.S_ISREG(path.stat().st_mode), 'non-independent-database-file')
    return path


def private_json(path, value):
    path = Path(path)
    with os.fdopen(os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), 'w') as output:
        json.dump(value, output, sort_keys=True)


def _sqlite_open(path):
    path = independent(path)
    for suffix in ('-wal', '-shm'):
        sidecar = Path(str(path)+suffix)
        if sidecar.exists() or sidecar.is_symlink(): independent(sidecar)
    return sqlite3.connect('file:'+quote(str(path), safe='/')+'?mode=ro', uri=True, timeout=10)


def sqlite_inventory(path):
    """Hashes only: no schema text, row values or original credentials escape."""
    try:
        with closing(_sqlite_open(path)) as connection:
            need(connection.execute('PRAGMA integrity_check').fetchone() == ('ok',), 'sqlite-integrity-check-failed')
            schema = connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
            checksum = hashlib.sha256(); count = 0
            for kind, name, _, _ in schema:
                if kind != 'table': continue
                rows = []
                for row in connection.execute('SELECT * FROM "'+name.replace('"','""')+'"'):
                    values = [{'bytes_sha256': sha(item), 'size': len(item)} if isinstance(item, bytes) else item for item in row]
                    rows.append(sha(canonical(values))); count += 1
                    need(count <= 1000000, 'synthetic-database-row-limit')
                checksum.update(canonical([name, sorted(rows)]))
            return {'schema_sha256': sha(canonical(schema)), 'data_sha256': checksum.hexdigest(), 'row_count': count}
    except Blocked: raise
    except Exception: raise Blocked('sqlite-inspection-failed') from None


def sqlite_backup(source, backup):
    source = independent(source); backup = Path(backup)
    independent(backup.parent, directory=True)
    info = source.stat()
    try:
        descriptor = os.open(backup, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600); os.close(descriptor)
        with closing(_sqlite_open(source)) as current, closing(sqlite3.connect(backup, timeout=10)) as target:
            journal = current.execute('PRAGMA journal_mode').fetchone()[0].lower()
            need(journal in ('wal','delete','truncate','persist'),'sqlite-journal-mode-unsupported')
            current.backup(target)
            # A portable private snapshot must not depend on a WAL/shm that
            # belonged to the live source. Older SQLite cannot reopen that
            # copied WAL header read-only until its journal mode is flattened.
            target.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            need(target.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',),'sqlite-snapshot-journal-not-flattened')
        return {**sqlite_inventory(backup), 'file_sha256': file_sha(backup),
                'mode': stat.S_IMODE(info.st_mode), 'uid': info.st_uid, 'gid': info.st_gid, 'journal_mode':journal}
    except Blocked: raise
    except Exception: raise Blocked('sqlite-backup-failed') from None


def sqlite_restore(target, backup, point):
    target, backup = independent(target), independent(backup)
    need(file_sha(backup) == point.get('file_sha256'), 'restore-backup-sha256-drift')
    need(sqlite_inventory(backup) == {key: point[key] for key in ('schema_sha256','data_sha256','row_count')}, 'restore-backup-content-drift')
    try:
        # Validate target/WAL links before opening the write connection.
        with closing(_sqlite_open(target)): pass
        with closing(_sqlite_open(backup)) as original, closing(sqlite3.connect(target, timeout=10)) as current:
            original.backup(current); current.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            journal = point.get('journal_mode')
            need(journal in ('wal','delete','truncate','persist'),'original-sqlite-journal-mode-unavailable')
            need(current.execute('PRAGMA journal_mode='+journal).fetchone()[0].lower() == journal,'original-sqlite-journal-mode-not-restored')
        os.chmod(target, point['mode'])
        if target.stat().st_uid != point['uid'] or target.stat().st_gid != point['gid']: os.chown(target, point['uid'], point['gid'])
        measured = sqlite_inventory(target)
        need(measured == {key: point[key] for key in measured}, 'restored-sqlite-schema-data-differ')
        return measured
    except Blocked: raise
    except Exception: raise Blocked('sqlite-restore-failed') from None


def check_known_work(work, owner, *, blocked):
    need(isinstance(work, dict) and work.get('kind') == 'rainbond-known-harness-work'
         and work.get('scope_owner') == owner and work.get('submissions_blocked') is True
         and work.get('actor_writes_blocked') is blocked and work.get('all_known_requests_terminal') is True,
         'known-harness-writes-not-blocked-or-terminal')
    def no_queue_claims(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if 'queue' in key.lower(): need(item is False or item is None, 'unknown-queue-zero-claim-rejected')
                no_queue_claims(item)
        elif isinstance(value, list):
            for item in value: no_queue_claims(item)
    no_queue_claims(work)
    for key, identity in (('requests', 'event_id'), ('jobs', 'uid')):
        rows = work.get(key)
        need(isinstance(rows, list) and rows and all(isinstance(row, dict) and isinstance(row.get(identity), str)
             and row[identity] and row.get('status') in ('success','failure','succeeded','failed','Succeeded','Failed','Complete') for row in rows),
             'known-harness-work-incomplete')
        need(len({row[identity] for row in rows}) == len(rows), 'duplicate-known-work-identity')
    return sha(canonical(work))


def _run(context, arguments, *, input_data=None, timeout=180):
    if arguments and str(arguments[0]) == 'git':
        arguments = ['git','-c','safe.directory='+str(ROOT),*arguments[1:]]
    try:
        if callable(context.get('command')):
            value = context['command']([str(part) for part in arguments], input_data=input_data, timeout=timeout)
            raw = value.encode() if isinstance(value, str) else value
        else:
            env = {key: os.environ[key] for key in ('PATH','LANG','LC_ALL','TMPDIR') if key in os.environ}
            done = subprocess.run([str(part) for part in arguments], input=input_data, capture_output=True, env=env, timeout=timeout)
            need(done.returncode == 0, 'private-command-failed'); raw = done.stdout
        need(isinstance(raw, bytes) and len(raw) <= MAX_PRIVATE, 'private-command-output-limit')
        return raw
    except Blocked: raise
    except Exception: raise Blocked('private-command-failed') from None


def _kc(context, *arguments):
    try:
        raw = context['kc'](*arguments)
        need(isinstance(raw, (str, bytes)) and len(raw) <= 8*1024**2, 'control-response-limit')
        return json.loads(raw) if raw else {}
    except Blocked: raise
    except Exception: raise Blocked('control-plane-read-or-patch-failed') from None


def _host_facts():
    return {'system': platform.system(), 'uid': os.geteuid(), 'container': Path('/.dockerenv').is_file(),
            'architecture': {'x86_64':'amd64','aarch64':'arm64','arm64':'arm64'}.get(platform.machine()),
            'namespaces': {key: os.readlink('/proc/self/ns/'+key) for key in ('net','pid','mnt','cgroup')} if platform.system() == 'Linux' else {}}


def _guard(context):
    env, owner = context.get('environment', {}), context.get('ownership', {})
    need(env.get('RUNNER_ENVIRONMENT') == 'github-hosted' and env.get('GITHUB_REPOSITORY') == 'goodrain/rainbond'
         and env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch' and env.get('GITHUB_REF') == 'refs/heads/main'
         and env.get('GITHUB_WORKFLOW_REF') == 'goodrain/rainbond/.github/workflows/release-613-acceptance.yml@refs/heads/main', 'official-owned-inner-required')
    need(all(re.fullmatch('[1-9][0-9]*',env.get(key,'')) for key in ('GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT')),
         'actual-run-and-attempt-required')
    need(isinstance(owner,dict) and type(owner.get('schema_version')) is int and owner['schema_version'] == 1
         and owner.get('kind') == 'rainbond-controlled612-isolation' and owner.get('source') == 'owned-driver-inspection'
         and re.fullmatch('[a-f0-9]{64}',owner.get('container_id','')) and re.fullmatch('[a-f0-9]{64}',owner.get('network_id',''))
         and owner.get('internal_network') is True and owner.get('published_ports') == []
         and owner.get('actor_container_ids') == [owner['container_id']]
         and type(owner.get('run_id')) is int and owner['run_id'] == int(env['GITHUB_RUN_ID'])
         and type(owner.get('run_attempt')) is int and owner['run_attempt'] == int(env['GITHUB_RUN_ATTEMPT']),
         'run-owner-missing-or-foreign')
    actual_owner = owner.get('owner',owner.get('scope_owner'))
    pattern = 'rbacc'+re.escape(env['GITHUB_RUN_ID'])+'a'+re.escape(env['GITHUB_RUN_ATTEMPT'])+'-[a-f0-9]{12}'
    need(isinstance(actual_owner,str) and re.fullmatch(pattern,actual_owner)
         and owner.get('owner',actual_owner) == owner.get('scope_owner',actual_owner) == context.get('owner'),
         'run-owner-missing-or-foreign')
    expected_source = context.get('expected',{}).get('source_commits',{}).get('rainbond')
    need(re.fullmatch('[a-f0-9]{40}',env.get('GITHUB_SHA','')) and env['GITHUB_SHA'] == expected_source
         and env.get('GITHUB_WORKFLOW_SHA',expected_source) == expected_source, 'restore-source-sha-not-reviewed')
    need(_run(context,['git','--no-replace-objects','-C',ROOT,'rev-parse','HEAD']).decode().strip() == expected_source, 'restore-code-differs-from-dispatch-source')
    facts = _host_facts()
    need(facts['system'] == 'Linux' and facts['uid'] == 0 and facts['container'] is True
         and facts['architecture'] == context.get('architecture'), 'native-private-root-inner-required')
    inner, outer = owner.get('inner_namespaces'), owner.get('outer_namespaces')
    need(isinstance(inner,dict) and set(inner) == {'net','pid','mnt','cgroup'}
         and all(re.fullmatch(key+r':\[[0-9]+\]',inner[key]) for key in inner), 'actual-inner-namespace-identities-required')
    need(inner == facts['namespaces'] and isinstance(outer, dict) and set(outer) == set(inner)
         and all(re.fullmatch(key+r':\[[0-9]+\]',str(outer[key])) and inner[key] != outer[key] for key in inner), 'inner-namespace-owner-mismatch')
    private = independent(context['private_root'], directory=True); output = independent(context['output'],directory=True)
    need(not os.path.samefile(private,output), 'private-restore-data-must-be-outside-evidence')
    temporary = independent(env['RUNNER_TEMP'], directory=True)
    need(temporary in private.parents and temporary in output.parents and private != output
         and private not in output.parents and output not in private.parents and private.stat().st_mode & 0o077 == 0,
         'private-restore-data-must-be-outside-evidence')
    config = independent(context['kubeconfig'])
    need(config.stat().st_mode & 0o077 == 0, 'inner-kubeconfig-must-be-private')
    try: import yaml
    except ImportError: raise Blocked('pyyaml-required-in-native-tools') from None
    value = yaml.safe_load(config.read_text())
    for cluster in value.get('clusters', []):
        server = urlsplit(cluster['cluster']['server'])
        need(server.scheme == 'https' and server.hostname in ('127.0.0.1','localhost','::1') and not server.username and not server.password,
             'only-inner-loopback-kubernetes-is-supported')
    need(value.get('clusters'), 'kubernetes-target-missing')
    rbd_uid, cluster_uid = _cluster_uids(context)
    for name, expected_uid in ((NAMESPACE,rbd_uid),('kube-system',cluster_uid)):
        actual = _kc(context, 'get','namespace',name,'-o','json')
        need(actual.get('metadata',{}).get('uid') == expected_uid, 'owned-cluster-namespace-uid-drift')
    nodes = _kc(context, 'get','nodes','-o','json')['items']
    need(len(nodes) == 1 and nodes[0]['status']['nodeInfo']['architecture'] == context['architecture'], 'single-native-owned-node-required')
    for name in ('app_observer','known_work_observer','set_harness_writes'):
        need(callable(context.get(name)), 'reviewed-'+name+'-required')
    return actual_owner


def _cluster_uids(context):
    owner = context['ownership']
    rbd = owner.get('rbd_system_uid',owner.get('namespace_uid'))
    cluster = owner.get('cluster_uid',owner.get('kube_system_uid'))
    need(isinstance(rbd,str) and rbd and isinstance(cluster,str) and cluster
         and owner.get('namespace_uid',rbd) == rbd and owner.get('kube_system_uid',cluster) == cluster,
         'canonical-cluster-and-rbd-system-uids-must-not-be-mixed')
    return rbd,cluster


class PrivateRestorePoint:
    __slots__ = ('owner','directory','manifest_sha256')
    def __init__(self, owner, directory, manifest_sha256):
        self.owner, self.directory, self.manifest_sha256 = owner, Path(directory), manifest_sha256
    def __repr__(self): return '<PrivateRestorePoint>'


def _blocked(stage, error, **extra):
    return {'kind':'rainbond-restore-blocked','captured':False,'rollback_passed':False,'stage':stage,
            'blocked_reason':error.code if isinstance(error, Blocked) else 'unclassified-private-restore-failure', **extra}


def capture_restore_point(context):
    try:
        _guard(context)
        return _capture(context)
    except Exception as error: return _blocked('capture', error)


def restore_and_verify(context, handle):
    try:
        _guard(context)
        return _restore(context, handle)
    except Exception as error: return _blocked('restore', error)


def _trusted_baseline(context):
    lock = context.get('baseline_lock', {})
    need(isinstance(lock, dict) and isinstance(lock.get('value'), dict), 'reviewed-baseline-lock-required')
    raw = _run(context, ['git','--no-replace-objects','-C',ROOT,'show','HEAD:hack/offline-acceptance-assets/baseline-6.12.json'])
    need(sha(raw) == lock.get('sha256') == lock.get('reference',{}).get('sha256')
         and json.loads(raw) == lock['value'], 'baseline-lock-source-mismatch')
    value = lock['value']
    need(value.get('kind') == 'rainbond-historical-offline-baseline' and value.get('complete') is True
         and value.get('native_image_provenance_verified') is True and value.get('release') == VERSION
         and value.get('core_commit') == BASELINE, 'official-612-baseline-unverified')
    folder = independent(context['materials']['baseline_folder'], directory=True)
    sums = independent(folder/'SHA256SUMS')
    need(file_sha(sums) == context['materials']['baseline_sums_sha256'], 'baseline-folder-checksums-drift')
    files = value['architectures'][context['architecture']]['files']
    chart = next((row for row in files if row['name'] == 'offline-packages/rainbond.tgz'), None)
    need(chart is not None, 'original-chart-not-in-baseline')
    chart_path = independent(context['original_chart']['path'])
    need(chart_path == folder/'offline-packages/rainbond.tgz' and file_sha(chart_path) == chart['sha256'] == context['original_chart']['sha256'], 'original-chart-source-mismatch')
    values = independent(context['original_values']['path'])
    need(Path(context['private_root']).absolute() in values.parents and values.stat().st_mode & 0o077 == 0, 'original-values-must-remain-private')
    need(file_sha(values) == context['original_values']['sha256'], 'original-values-file-drift')
    actual = _run(context, ['helm','get','values','rainbond','-n',NAMESPACE,'--all','-o','json','--kubeconfig',context['kubeconfig']])
    need(json.loads(actual) == json.loads(values.read_bytes()), 'values-not-observed-from-original-release')
    import yaml
    rendered = _run(context, ['helm','template','rainbond',chart_path,'-n',NAMESPACE,'--values',values])
    objects = []
    for document in yaml.safe_load_all(rendered):
        if document: objects.extend(document.get('items',[]) if document.get('kind') == 'List' else [document])
    declarations = {row['metadata']['name']: row['spec'] for row in objects
                    if row.get('kind') == 'RbdComponent' and row.get('metadata',{}).get('name') in UPDATED}
    need(set(declarations) == set(UPDATED), 'original-chart-four-specs-unavailable')
    graph = value['architectures'][context['architecture']]['platform_archive']['images']
    return {'lock_sha256': lock['sha256'], 'chart_sha256': chart['sha256'], 'values_sha256': file_sha(values),
            'declarations': declarations, 'images': graph}


def _subset(observed, declared):
    if isinstance(declared, dict): return isinstance(observed, dict) and all(key in observed and _subset(observed[key], item) for key,item in declared.items())
    return observed == declared


def _resource(context, kind, name):
    value = _kc(context, '-n',NAMESPACE,'get',kind,name,'-o','json')
    need(value.get('metadata',{}).get('name') == name and value['metadata'].get('uid') and isinstance(value.get('spec'), dict), 'controlled-resource-unavailable')
    return value


def _selector(workload):
    labels = workload['spec'].get('selector',{}).get('matchLabels')
    need(isinstance(labels, dict) and labels and all(re.fullmatch('[A-Za-z0-9_./-]+', str(key)) and re.fullmatch('[A-Za-z0-9_.-]+', str(value)) for key,value in labels.items()), 'controlled-workload-selector-unsupported')
    return ','.join(key+'='+value for key,value in sorted(labels.items()))


def _pods(context, workload):
    pods = _kc(context,'-n',NAMESPACE,'get','pods','-l',_selector(workload),'-o','json')['items']
    uid = workload['metadata']['uid']
    if workload['metadata']['name'] == 'rbd-chaos': kind, owners = 'DaemonSet', {uid}
    else:
        kind = 'ReplicaSet'
        replicas = _kc(context,'-n',NAMESPACE,'get','replicasets','-o','json')['items']
        owners = {row['metadata']['uid'] for row in replicas if any(owner.get('kind') == 'Deployment' and owner.get('uid') == uid
                  and owner.get('controller') is True for owner in row.get('metadata',{}).get('ownerReferences',[]))}
    return [pod for pod in pods if any(owner.get('kind') == kind and owner.get('uid') in owners and owner.get('controller') is True
            for owner in pod.get('metadata',{}).get('ownerReferences',[]))]



def _legacy_ids(graph, role):
    selected = [(reference,row) for reference,row in graph.items() if reference.split('@')[0].rsplit('/',1)[-1].split(':')[0] == role]
    need(len(selected) == 1, 'one-official-native-image-required')
    reference, row = selected[0]
    return reference, {row[key] for key in ('index_digest','manifest_digest','config_digest')}


def _image_id(value):
    match = re.search(r'(sha256:[a-f0-9]{64})$', str(value))
    return match.group(1) if match else ''


def _observe_four(context, controls, graph, *, legacy=True):
    result = []
    for name,(kind,role) in UPDATED.items():
        current = _resource(context, kind, name)
        need(current['metadata']['uid'] == controls[name]['metadata']['uid'], 'controlled-workload-uid-changed')
        need(current.get('status',{}).get('observedGeneration',0) >= current['metadata']['generation'], 'controller-generation-not-observed')
        pods = [pod for pod in _pods(context,current) if not pod.get('metadata',{}).get('deletionTimestamp')]
        need(pods, 'restored-workload-pods-not-ready')
        allowed = _legacy_ids(graph,role)[1] if legacy else {
            _image_id(context['expected']['platform_images'][role]['image']),
            _image_id(context['expected']['platform_images'][role]['children'][context['architecture']]),
            context['expected']['platform_images'][role]['configs'][context['architecture']]}
        for pod in pods:
            names = {row['name'] for row in pod['spec']['containers'] if row['image'].split('@')[0].rsplit('/',1)[-1].split(':')[0] == role}
            states = [row for row in pod.get('status',{}).get('containerStatuses',[]) if row.get('name') in names]
            need(len(states) == 1 and states[0].get('ready') is True and _image_id(states[0].get('imageID')) in allowed, 'actual-four-platform-image-not-verified')
            result.append({'component':name,'pod_uid':pod['metadata']['uid'],'image_id':_image_id(states[0]['imageID'])})
    return result


def _operator(context,graph=None):
    rows = _kc(context,'-n',NAMESPACE,'get','deployments','-o','json')['items']
    selected = [row for row in rows if any(container.get('image','').split('@')[0].rsplit('/',1)[-1].split(':')[0] == 'rainbond-operator' for container in row.get('spec',{}).get('template',{}).get('spec',{}).get('containers',[]))]
    need(len(selected) == 1 and selected[0].get('spec',{}).get('replicas',1) > 0, 'original-operator-deployment-unavailable')
    operator = selected[0]
    need(operator.get('metadata',{}).get('name') not in {*UPDATED,'rbd-mq'}, 'operator-must-be-independent-of-retained-mq-and-four-writers')
    if graph is not None:
        allowed = _legacy_ids(graph,'rainbond-operator')[1]
        pods = _pods(context,operator)
        states = [state for pod in pods for state in pod.get('status',{}).get('containerStatuses',[])
                  if any(container.get('name') == state.get('name') and container.get('image','').split('@')[0].rsplit('/',1)[-1].split(':')[0] == 'rainbond-operator'
                         for container in pod.get('spec',{}).get('containers',[]))]
        need(states and all(state.get('ready') is True and _image_id(state.get('imageID')) in allowed for state in states), 'original-operator-image-not-verified')
    return operator


def _controls(context, baseline):
    controls, components = {}, {}
    for name,(kind,role) in UPDATED.items():
        component = _resource(context,'rbdcomponent',name)
        need(_subset(component['spec'],baseline['declarations'][name]), 'original-spec-does-not-match-trusted-chart')
        controls[name], components[name] = _resource(context,kind,name), component
    return controls, components, _operator(context,baseline['images'])


def _patch_spec(context, kind, name, identity, spec, private):
    allowed = ((name in UPDATED and kind in ('rbdcomponent',UPDATED[name][0]))
               or (name == identity.get('operator_name') and name not in UPDATED and kind == 'deployment'))
    need(name != 'rbd-mq' and allowed, 'foreign-or-mq-control-mutation-rejected')
    current = _resource(context,kind,name)
    need(current['metadata']['uid'] == identity['uid'], 'control-owner-uid-drift')
    patch = [{'op':'test','path':'/metadata/uid','value':identity['uid']},
             {'op':'test','path':'/metadata/resourceVersion','value':current['metadata']['resourceVersion']},
             {'op':'replace','path':'/spec','value':spec}]
    path = private/('patch-'+secrets.token_hex(6)+'.json'); private_json(path,patch)
    try: _kc(context,'-n',NAMESPACE,'patch',kind,name,'--type=json','--patch-file='+str(path),'-o','json')
    finally: path.unlink(missing_ok=True)


def _wait(context, predicate, code):
    deadline = time.monotonic()+context.get('control_timeout',300)
    while True:
        if predicate(): return
        need(time.monotonic() < deadline, code)
        time.sleep(min(.1,context.get('control_timeout',300)))


def _gate(context, blocked, *, check_jobs=True):
    owner = context['owner']
    value = context['set_harness_writes'](blocked,owner)
    need(isinstance(value,dict) and value.get('blocked') is blocked and value.get('owner') == owner, 'harness-write-gate-not-applied')
    work = context['known_work_observer'](); check_known_work(work,owner,blocked=blocked)
    jobs = _kc(context,'-n',NAMESPACE,'get','jobs','-o','json')['items'] if check_jobs else []
    need(not any(job.get('status',{}).get('active',0) or not any(condition.get('status') == 'True' and condition.get('type') in ('Failed','Complete') for condition in job.get('status',{}).get('conditions',[])) for job in jobs), 'post-upgrade-jobs-not-terminal')
    return work


def _stop(context, controls, operator, private):
    operator_id = {'uid':operator['metadata']['uid'],'operator_name':operator['metadata']['name']}
    paused = json.loads(json.dumps(operator['spec'])); paused['replicas'] = 0
    _patch_spec(context,'deployment',operator['metadata']['name'],operator_id,paused,private)
    _wait(context,lambda:not _pods(context,operator),'operator-did-not-stop')
    nodes = _kc(context,'get','nodes','-o','json')['items']
    need(all(STOP_LABEL not in node.get('metadata',{}).get('labels',{}) for node in nodes),'restore-stop-selector-already-owned')
    for name,(kind,_) in UPDATED.items():
        workload = controls[name]; stopped = json.loads(json.dumps(workload['spec']))
        if kind == 'deployment': stopped['replicas'] = 0
        else: stopped['template']['spec'].setdefault('nodeSelector',{})[STOP_LABEL] = sha(context['owner'].encode())[:32]
        _patch_spec(context,kind,name,{'uid':workload['metadata']['uid']},stopped,private)
    for name in UPDATED: _wait(context,lambda name=name:not _pods(context,controls[name]),'platform-writer-did-not-stop')


def _resume(context, controls, components, operator, private):
    for name in UPDATED:
        _patch_spec(context,'rbdcomponent',name,{'uid':components[name]['metadata']['uid']},components[name]['spec'],private)
    for name,(kind,_) in UPDATED.items():
        _patch_spec(context,kind,name,{'uid':controls[name]['metadata']['uid']},controls[name]['spec'],private)
    _patch_spec(context,'deployment',operator['metadata']['name'],{'uid':operator['metadata']['uid'],'operator_name':operator['metadata']['name']},operator['spec'],private)
    def ready():
        for name,(kind,_) in UPDATED.items():
            current = _resource(context,kind,name)
            if current['spec'] != controls[name]['spec'] or not _pods(context,current): return False
            if not all(pod.get('status',{}).get('containerStatuses') and all(state.get('ready') is True for state in pod['status']['containerStatuses']) for pod in _pods(context,current)): return False
        current_operator = _resource(context,'deployment',operator['metadata']['name'])
        operator_pods = _pods(context,current_operator)
        return (current_operator['spec'] == operator['spec'] and current_operator.get('status',{}).get('observedGeneration',0) >= current_operator['metadata']['generation']
            and bool(operator_pods) and all(pod.get('status',{}).get('containerStatuses') and all(state.get('ready') is True for state in pod['status']['containerStatuses']) for pod in operator_pods))
    _wait(context,ready,'writers-or-operator-not-resumed')
    for name in UPDATED: need(_resource(context,'rbdcomponent',name)['spec'] == components[name]['spec'],'operator-reverted-original-four-specs')


def _bound_path(context, pod, container, file, *, allow_missing=False):
    target = PurePosixPath(file)
    need(target.is_absolute() and '..' not in target.parts,'unsupported-database-path')
    mounts = [row for row in container.get('volumeMounts',[]) if target == PurePosixPath(row['mountPath']) or PurePosixPath(row['mountPath']) in target.parents]
    need(mounts,'database-not-on-observed-persistent-volume'); mount = max(mounts,key=lambda row:len(row['mountPath']))
    need(not mount.get('subPathExpr') and not mount.get('readOnly'), 'database-mount-is-not-a-bound-writer')
    volumes = [row for row in pod['spec']['volumes'] if row['name'] == mount['name']]
    need(len(volumes) == 1,'database-volume-ambiguous'); volume = volumes[0]
    binding = {'mount':mount,'volume_name':volume['name']}
    if volume.get('persistentVolumeClaim'):
        claim = volume['persistentVolumeClaim']['claimName']
        pvc = _kc(context,'-n',NAMESPACE,'get','pvc',claim,'-o','json')
        need(pvc.get('status',{}).get('phase') == 'Bound','database-pvc-not-bound')
        pv = _kc(context,'get','pv',pvc['spec']['volumeName'],'-o','json')
        need(pv.get('spec',{}).get('claimRef',{}).get('uid') == pvc['metadata']['uid'],'database-pv-claim-binding-drift')
        host = pv['spec'].get('local',pv['spec'].get('hostPath',{})).get('path')
        binding.update(claim=claim,pvc_uid=pvc['metadata']['uid'],pv=pv['metadata']['name'],pv_uid=pv['metadata']['uid'])
    else: host = volume.get('hostPath',{}).get('path')
    need(isinstance(host,str) and Path(host).is_absolute(),'database-storage-layout-unsupported')
    sub = PurePosixPath(mount.get('subPath',''))
    need(not sub.is_absolute() and '..' not in sub.parts,'database-subpath-unsupported')
    path = Path(host)/str(sub)/str(target.relative_to(PurePosixPath(mount['mountPath'])))
    if allow_missing:
        need(not any(part.is_symlink() for part in (path,*path.parents)), 'linked-cnb-marker-path')
        independent(Path(host),directory=True)
    else: independent(path)
    binding.update(path=str(path),host=host)
    return binding


def _running_pod(context, workload):
    pods = [row for row in _pods(context,workload) if not row.get('metadata',{}).get('deletionTimestamp')]
    need(len(pods) == 1,'one-database-source-pod-required')
    return pods[0]


def _flags(container):
    argv = [*container.get('command',[]),*container.get('args',[])]
    if len(argv) >= 3 and Path(argv[0]).name in ('sh','bash') and argv[1] in ('-c','-ec'): argv = shlex.split(argv[2])+argv[3:]
    result = {}
    for index,item in enumerate(argv):
        if item.startswith('--'):
            key,sep,value = item.partition('=')
            if not sep and index+1 < len(argv) and not argv[index+1].startswith('--'): value = argv[index+1]
            result[key] = value
    return result


def _env(context,pod,container,key,default=''):
    rows = [row for row in container.get('env',[]) if row.get('name') == key]
    need(len(rows) <= 1,'ambiguous-database-environment')
    if not rows:
        # An imported ConfigMap/Secret can change any database selector or path.
        # Do not guess image/application defaults from a leftover SQLite file.
        sources = container.get('envFrom')
        need(sources is None or isinstance(sources,list) and not sources,
             'database-environment-source-unresolved')
        value = default
    # Explicit env entries override envFrom, including an explicit valueFrom.
    elif isinstance(rows[0].get('value'),str): value = rows[0]['value']
    else:
        # Values stay in this process only, never an argv, report or diagnostic.
        value = _run(context,[KUBECTL,'--kubeconfig',context['kubeconfig'],'-n',NAMESPACE,'exec',pod['metadata']['name'],'-c',container['name'],'--','printenv',key]).decode().strip()
    # Do not reconstruct Kubernetes/shell/application expansion or use a host
    # environment. A matching leftover literal path is not the effective path.
    need(isinstance(value,str) and '$' not in value and '`' not in value,
         'database-environment-reference-unresolved')
    return value


def _databases(context,controls,private,*,capture,graph=None):
    result = []
    for name,slot in (('rbd-api','region'),('rbd-app-ui','console')):
        pod = _running_pod(context,controls[name]); role = UPDATED[name][1]
        containers = [row for row in pod['spec']['containers'] if row['image'].split('@')[0].rsplit('/',1)[-1].split(':')[0] == role]
        need(len(containers) == 1,'one-original-database-client-container-required'); container = containers[0]
        flags = _flags(container)
        if slot == 'region' and '--db-type' in flags:
            mode = flags['--db-type']
        else:
            mode = _env(context,pod,container,'DB_TYPE','mysql' if slot == 'region' else 'sqlite3')
        if mode in ('sqlite','sqlite3'):
            file = '/db/region.sqlite3' if slot == 'region' else _env(context,pod,container,'DATA_DIR','/app/data').rstrip('/')+'/db.sqlite3'
            result.append({'slot':slot,'type':'sqlite','binding':_bound_path(context,pod,container,file),'backup':str(private/(slot+'.sqlite3'))})
        elif mode == 'mysql':
            if slot == 'region':
                dsn = flags.get('--mysql','')
                if dsn.startswith('$(') and dsn.endswith(')'): dsn = _env(context,pod,container,dsn[2:-1])
                match = re.search(r'@tcp\(([^)]+)\)/([A-Za-z0-9_]+)(?:\?|$)',dsn)
                need(match,'original-region-mysql-binding-unsupported'); host, database = match.groups(); host = host.split(':')[0]
            else: host,database = _env(context,pod,container,'MYSQL_HOST','127.0.0.1'),_env(context,pod,container,'MYSQL_DB','console')
            need(re.fullmatch('[A-Za-z0-9_]+',database) and re.fullmatch('[a-z0-9][a-z0-9.-]*',host), 'external-or-unknown-mysql-binding')
            service_name = host.split('.')[0]
            need(host in (service_name,service_name+'.'+NAMESPACE,service_name+'.'+NAMESPACE+'.svc',service_name+'.'+NAMESPACE+'.svc.cluster.local'),'nonlocal-mysql-service-rejected')
            endpoints = _kc(context,'-n',NAMESPACE,'get','endpoints',service_name,'-o','json')
            addresses = [address for subset in endpoints.get('subsets',[]) for address in subset.get('addresses',[])]
            ports = [port.get('port') for subset in endpoints.get('subsets',[]) for port in subset.get('ports',[])]
            need(len(addresses) == 1 and addresses[0].get('targetRef',{}).get('kind') == 'Pod' and ports == [3306], 'mysql-service-target-or-port-unsupported')
            target = addresses[0]['targetRef']; database_pod = _kc(context,'-n',NAMESPACE,'get','pod',target['name'],'-o','json')
            need(database_pod['metadata']['uid'] == target['uid'],'mysql-pod-identity-drift')
            selected = [row for row in database_pod['spec']['containers'] if row.get('image','').split('@')[0].rsplit('/',1)[-1].split(':')[0] in ('mysql','mariadb','rbd-db')]
            need(len(selected) == 1 and isinstance(graph,dict),'mysql-existing-tools-container-unsupported')
            image_role = selected[0]['image'].split('@')[0].rsplit('/',1)[-1].split(':')[0]
            statuses = [row for row in database_pod.get('status',{}).get('containerStatuses',[]) if row.get('name') == selected[0]['name']]
            need(len(statuses) == 1 and statuses[0].get('ready') is True and statuses[0].get('containerID')
                 and _image_id(statuses[0].get('imageID')) in _legacy_ids(graph,image_role)[1], 'original-mysql-process-or-image-unverified')
            result.append({'slot':slot,'type':'mysql','database':database,'pod':target['name'],'pod_uid':target['uid'],
                           'container':selected[0]['name'],'container_id':statuses[0]['containerID'],'image_id':_image_id(statuses[0]['imageID']),'backup':str(private/(slot+'.sql'))})
        else: raise Blocked('original-database-type-unsupported')
    return result


MYSQL_DEFAULTS = r'''set -eu
umask 077
file=$1
made=no
ok=no
trap 'if [ "$made" = yes ] && [ "$ok" != yes ]; then rm -f -- "$file"; fi' EXIT
command -v mysql >/dev/null
command -v mysqldump >/dev/null
command -v sed >/dev/null
user=root
pass=${MYSQL_ROOT_PASSWORD:-}
if [ -z "$pass" ] && [ -n "${MYSQL_ROOT_PASSWORD_FILE:-}" ]; then pass=$(cat "$MYSQL_ROOT_PASSWORD_FILE"); fi
if [ -z "$pass" ]; then
 user=${MYSQL_USER:-}
 pass=${MYSQL_PASSWORD:-}
 if [ -z "$pass" ] && [ -n "${MYSQL_PASSWORD_FILE:-}" ]; then pass=$(cat "$MYSQL_PASSWORD_FILE"); fi
fi
case "$user" in ''|*[!a-zA-Z0-9_]*) exit 42;; esac
[ -n "$pass" ]
case "$pass" in *"
"*|*"$(printf '\r')"*) exit 42;; esac
escaped=$(printf '%s' "$pass" | sed 's/\\/\\\\/g;s/"/\\"/g')
set -C
printf '[client]\nuser=%s\npassword="%s"\nhost=127.0.0.1\n' "$user" "$escaped" > "$file"
made=yes
chmod 600 "$file"
ok=yes
'''


def _mysql_argv(context, database, *command):
    current = _kc(context,'-n',NAMESPACE,'get','pod',database['pod'],'-o','json')
    statuses = [row for row in current.get('status',{}).get('containerStatuses',[]) if row.get('name') == database['container']]
    need(current.get('metadata',{}).get('uid') == database['pod_uid'] and len(statuses) == 1 and statuses[0].get('ready') is True
         and statuses[0].get('containerID') == database['container_id'] and _image_id(statuses[0].get('imageID')) == database['image_id'], 'mysql-server-pod-or-process-replaced')
    return [KUBECTL,'--kubeconfig',context['kubeconfig'],'-n',NAMESPACE,'exec','-i',database['pod'],'-c',database['container'],'--',*command]


def _mysql_client_argv(context,database,tool,defaults,*arguments):
    need(tool in ('mysql','mysqldump') and re.fullmatch(r'/tmp/rainbond-restore-[a-f0-9]{32}\.cnf',defaults),
         'owned-private-mysql-client-config-required')
    # defaults-extra-file still permits later user/login files to redirect the
    # target. Use only our file, isolate HOME/login paths, and pin the transport
    # again on the CLI so the original Pod's localhost:3306 is the actual server.
    return _mysql_argv(context,database,'env','HOME='+defaults+'.home','MYSQL_TEST_LOGIN_FILE=/dev/null',tool,
        '--defaults-file='+defaults,'--protocol=TCP','--host=127.0.0.1','--port=3306',*arguments)


def _mysql_with_defaults(context, database, action):
    file = '/tmp/rainbond-restore-'+secrets.token_hex(16)+'.cnf'
    created = False
    try:
        _run(context,_mysql_argv(context,database,'sh','-ec',MYSQL_DEFAULTS,'restore-private',file)); created = True
        return action(file)
    finally:
        if created: _run(context,_mysql_argv(context,database,'rm','-f','--',file))


def _mysql_dump(context,database,destination):
    def dump(defaults):
        schema = database['database']
        need(re.fullmatch('[A-Za-z0-9_]+',schema), 'mysql-schema-name-unsupported')
        engines = _run(context,_mysql_client_argv(context,database,'mysql',defaults,'--batch','--skip-column-names',
            '--execute=SELECT DISTINCT ENGINE FROM information_schema.tables WHERE table_schema=\''+schema+'\' AND TABLE_TYPE=\'BASE TABLE\''))
        need(engines.strip() == b'InnoDB','mysql-nontransactional-or-empty-schema-unsupported')
        raw = _run(context,_mysql_client_argv(context,database,'mysqldump',defaults,'--single-transaction','--skip-lock-tables',
            '--no-tablespaces','--set-gtid-purged=OFF','--skip-comments','--skip-dump-date','--hex-blob','--skip-extended-insert','--order-by-primary',
            '--add-drop-database','--databases',schema),timeout=600)
        need(raw and b'DROP DATABASE' in raw and b'CREATE DATABASE' in raw, 'mysql-complete-schema-backup-unavailable')
        with os.fdopen(os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as output: output.write(raw)
        return {'file_sha256':sha(raw),'schema_data_sha256':sha(raw),'bytes':len(raw)}
    return _mysql_with_defaults(context,database,dump)


def _mysql_restore(context,database):
    backup = independent(database['backup'])
    need(file_sha(backup) == database['point']['file_sha256'],'restore-backup-sha256-drift')
    _mysql_with_defaults(context,database,lambda defaults:_run(context,_mysql_client_argv(context,database,'mysql',defaults,'--binary-mode'),input_data=backup.read_bytes(),timeout=600))
    verified = backup.parent/('verified-'+secrets.token_hex(6)+'.sql')
    measured = _mysql_dump(context,database,verified)
    need(measured['file_sha256'] == database['point']['file_sha256'],'restored-mysql-schema-data-differ')
    return {'schema_data_sha256':measured['schema_data_sha256']}


def _validate_binding(context,binding):
    independent(binding['path'])
    if binding.get('claim'):
        pvc = _kc(context,'-n',NAMESPACE,'get','pvc',binding['claim'],'-o','json')
        pv = _kc(context,'get','pv',binding['pv'],'-o','json')
        need(pvc['metadata']['uid'] == binding['pvc_uid'] and pv['metadata']['uid'] == binding['pv_uid']
             and pv['spec']['claimRef']['uid'] == binding['pvc_uid'], 'original-database-volume-identity-changed')
        host = pv['spec'].get('local',pv['spec'].get('hostPath',{})).get('path')
        need(host == binding['host'],'original-database-host-path-changed')


def _markers(context,controls,private):
    pod = _running_pod(context,controls['rbd-chaos'])
    candidates = [row for row in pod['spec']['containers'] if any(mount.get('mountPath') == '/grdata' for mount in row.get('volumeMounts',[]))]
    need(len(candidates) == 1,'original-cnb-marker-layout-unsupported')
    binding = _bound_path(context,pod,candidates[0],'/grdata/cnb/BP_DEPENDENCY_MIRROR',allow_missing=True)
    path = Path(binding['path']); result = {'binding':binding,'exists':path.exists()}
    if result['exists']:
        independent(path); need(path.stat().st_size <= 65536,'original-cnb-marker-limit')
        backup = private/'original-cnb-marker'; raw = path.read_bytes()
        with os.fdopen(os.open(backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as output: output.write(raw)
        info = path.stat(); result.update(backup=str(backup),sha256=sha(raw),mode=stat.S_IMODE(info.st_mode),uid=info.st_uid,gid=info.st_gid)
    return result


def _restore_markers(context,record):
    path = Path(record['binding']['path'])
    need(not any(part.is_symlink() for part in (path,*path.parents)),'cnb-marker-path-changed')
    if record['exists']:
        backup = independent(record['backup']); need(file_sha(backup) == record['sha256'],'cnb-marker-backup-drift')
        path.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
        if path.exists(): independent(path)
        with path.open('wb') as output: output.write(backup.read_bytes())
        os.chmod(path,record['mode']); os.chown(path,record['uid'],record['gid'])
        need(file_sha(path) == record['sha256'],'original-cnb-marker-not-restored')
    elif path.exists(): independent(path).unlink()
    return {'original_exists':record['exists'],'restored':True,'sha256':record.get('sha256')}


def _application(context):
    value = context['app_observer']()
    keys = ('service_id','namespace','pvc_uid','data_sha256','http_marker_sha256','actual_deploy_version')
    need(isinstance(value,dict) and all(isinstance(value.get(key),str) and value[key] for key in keys), 'original-app-observation-incomplete')
    need(all(re.fullmatch('[a-f0-9]{64}',value[key]) for key in ('data_sha256','http_marker_sha256')), 'original-app-data-http-hash-missing')
    return {key:value[key] for key in keys}


def _registry(context):
    need(callable(context.get('registry_observer')),'private-registry-manifest-observer-required')
    observed = context['registry_observer']()
    service = _kc(context,'-n',NAMESPACE,'get','service','rbd-hub','-o','json')
    need(isinstance(observed,dict) and observed.get('http_status') == 200 and observed.get('manifest_verified') is True
         and observed.get('service_uid') == service['metadata']['uid']
         and re.fullmatch('[a-f0-9]{64}',observed.get('endpoint_sha256',''))
         and re.fullmatch('sha256:[a-f0-9]{64}',observed.get('manifest_digest','')), 'actual-registry-manifest-http-not-verified')
    return {key:observed[key] for key in ('http_status','service_uid','endpoint_sha256','manifest_digest','manifest_verified')}


def _capture(context):
    owner = context['owner']; baseline = _trusted_baseline(context)
    controls, components, operator = _controls(context,baseline)
    original_pods = _observe_four(context,controls,baseline['images'])
    app, registry = _application(context), _registry(context)
    mq = mq_retention.capture(context['kc'],MQ_SCOPE)
    work = context['known_work_observer'](); original_gate = work.get('actor_writes_blocked')
    need(type(original_gate) is bool,'original-harness-writer-state-unavailable')
    check_known_work(work,owner,blocked=original_gate)
    private = Path(context['private_root'])/('restore-point-'+secrets.token_hex(16)); private.mkdir(mode=0o700)
    databases = _databases(context,controls,private,capture=True,graph=baseline['images'])
    markers = _markers(context,controls,private)
    artifacts = {}
    for key,relative in (('original_chart','original-chart.tgz'),('original_values','original-values.json')):
        source = independent(context[key]['path']); destination = private/relative
        with os.fdopen(os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as target: target.write(source.read_bytes())
        need(file_sha(destination) == context[key]['sha256'], 'private-original-artifact-copy-drift')
        artifacts[key] = {'path':str(destination),'sha256':context[key]['sha256']}
    paused = False; gate_changed = False; ready = False
    try:
        gate_changed = True; _gate(context,True)
        paused = True; _stop(context,controls,operator,private)
        for database in databases:
            if database['type'] == 'sqlite':
                _validate_binding(context,database['binding'])
                database['point'] = sqlite_backup(database['binding']['path'],database['backup'])
            else: database['point'] = _mysql_dump(context,database,Path(database['backup']))
        record = {'schema_version':1,'kind':'rainbond-local-observed-restore-point','owner':owner,
            'rbd_system_uid':_cluster_uids(context)[0],'cluster_uid':_cluster_uids(context)[1],
            'run_id':context['ownership']['run_id'],'run_attempt':context['ownership']['run_attempt'],
            'architecture':context['architecture'],'baseline':baseline,'controls':controls,'components':components,'operator':operator,
            'databases':databases,'markers':markers,'app':app,'registry':registry,'mq':mq,'original_pods':original_pods,
            'known_work_sha256':sha(canonical(work)), 'artifacts':artifacts, 'producer_package':False}
        private_json(private/'point.json',record)
        ready = True
    finally:
        resumed = False
        try:
            if paused:
                _resume(context,controls,components,operator,private)
                _observe_four(context,controls,baseline['images'])
                mq_retention.verify(mq,mq_retention.capture(context['kc'],MQ_SCOPE))
                need(_application(context) == app,'original-app-changed-during-backup')
            resumed = True
        finally:
            # Never re-open a known harness writer when control restoration failed.
            if gate_changed and resumed: _gate(context,original_gate,check_jobs=False)
    need(ready,'restore-point-not-captured')
    return PrivateRestorePoint(owner,private,file_sha(private/'point.json'))


def _restore(context,handle):
    need(isinstance(handle,PrivateRestorePoint),'private-local-restore-handle-required')
    directory = independent(handle.directory,directory=True); root = independent(context['private_root'],directory=True)
    need(root in directory.parents and handle.owner == context['owner'],'foreign-private-restore-handle')
    source = independent(directory/'point.json')
    need(file_sha(source) == handle.manifest_sha256,'private-restore-point-manifest-drift')
    point = json.loads(source.read_bytes())
    need(point.get('owner') == handle.owner and point.get('producer_package') is False
         and point.get('run_id') == context['ownership']['run_id'] and point.get('run_attempt') == context['ownership']['run_attempt']
         and point.get('rbd_system_uid') == _cluster_uids(context)[0]
         and point.get('cluster_uid') == _cluster_uids(context)[1],'restore-point-cluster-scope-drift')
    need(point.get('kind') == 'rainbond-local-observed-restore-point' and type(point.get('schema_version')) is int and point['schema_version'] == 1
         and type(point.get('run_id')) is int and type(point.get('run_attempt')) is int
         and point.get('architecture') == context['architecture'], 'restore-point-schema-or-architecture-drift')
    for original in point.get('artifacts',{}).values():
        path = independent(original['path'])
        need(directory in path.parents and path.stat().st_mode & 0o077 == 0 and file_sha(path) == original['sha256'], 'private-original-artifact-drift')
    need(set(point.get('artifacts',{})) == {'original_chart','original_values'}, 'private-original-artifact-missing')
    current = _observe_four(context,point['controls'],point['baseline']['images'],legacy=False)
    need(any(row['image_id'] not in _legacy_ids(point['baseline']['images'],UPDATED[row['component']][1])[1] for row in current),
         'no-different-image-upgrade-observed')
    mq_retention.verify(point['mq'],mq_retention.capture(context['kc'],MQ_SCOPE))
    _gate(context,True)
    _stop(context,point['controls'],point['operator'],directory)
    measured = []
    try:
        for database in point['databases']:
            if database['type'] == 'sqlite':
                _validate_binding(context,database['binding'])
                result = sqlite_restore(database['binding']['path'],database['backup'],database['point'])
            else: result = _mysql_restore(context,database)
            measured.append({'slot':database['slot'],'type':database['type'],**result,'verified_before_writers_resumed':True})
        marker = _restore_markers(context,point['markers'])
        _resume(context,point['controls'],point['components'],point['operator'],directory)
        after = _observe_four(context,point['controls'],point['baseline']['images'])
        # Resume the real Operator and measure its settled result; no Cluster/MQ
        # rewrite or Helm release-secret editing is used to force this result.
        time.sleep(context.get('settle_seconds',1))
        after = _observe_four(context,point['controls'],point['baseline']['images'])
        mq = mq_retention.verify(point['mq'],mq_retention.capture(context['kc'],MQ_SCOPE))
        need(_application(context) == point['app'],'original-service-pvc-watermark-or-http-not-preserved')
        need(_registry(context) == point['registry'],'original-registry-manifest-not-available')
        check_known_work(context['known_work_observer'](),handle.owner,blocked=True)
        return {'schema_version':1,'kind':'rainbond-controlled-restore-evidence','rollback_passed':True,
            'scope':'controlled-four-components-and-databases','helm_release_metadata_restored':False,
            'original_chart_sha256':point['baseline']['chart_sha256'],'original_values_sha256':point['baseline']['values_sha256'],
            'restore_point_sha256':handle.manifest_sha256,'restore_point_kind':'local-observed-private-backup',
            'databases':measured,'marker':marker,'restored_four_pods':after,'mq_retention':mq,
            'original_service_id':point['app']['service_id'],'original_pvc_uid':point['app']['pvc_uid'],
            'original_app_data_sha256':point['app']['data_sha256'],'original_http_marker_sha256':point['app']['http_marker_sha256'],
            'registry_http_manifest_verified':True,'writers_and_operator_restored':True,'harness_writes_blocked':True}
    except Exception as error:
        return _blocked('restore-after-quiescence',error,harness_writes_blocked=True,manual_recovery_required=True)
