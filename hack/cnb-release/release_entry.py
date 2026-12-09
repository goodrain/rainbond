#!/usr/bin/env python3
"""Durable release journal and trusted GitHub observer.

State branches contain JSON data only. They are never checked out or executed.
All remote effects are restricted to workflow_dispatch; release publication
continues through the existing release workflow and its approval environments.
"""
import argparse
import base64
import copy
import gzip
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid

import continuation
import release_intent as intent

sys.path.append(str(Path(__file__).resolve().parents[1]/'release'))
from private_e2e_access import read_credential as e2e_credential

FILES = {'state.json', 'lock.json', 'manifest.json'}
PREFIX = 'automation/cnb-intents/'
LIMIT = 4 * 1024 * 1024


def encode(data):
    intent.record(data)
    return gzip.compress(data, mtime=0).hex().translate(str.maketrans('0123456789abcdef', 'ABCDEFGHIJKLMNOP'))


def decode(value):
    intent.require(isinstance(value, str) and len(value) <= LIMIT and len(value) % 2 == 0
                   and re.fullmatch('[A-P]+', value), 'invalid AP payload')
    data = bytes.fromhex(value.translate(str.maketrans('ABCDEFGHIJKLMNOP', '0123456789abcdef')))
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        result = stream.read(LIMIT + 1)
    intent.record(result)
    return result


class APIError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__('GitHub request failed (HTTP {})'.format(status))


class JournalConflict(APIError):
    """A non-force reference update lost its expected Git parent."""


class ScanFailure(ValueError):
    def __init__(self, code, run):
        self.code = code
        self.run = run
        super().__init__(code)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class API:
    def __init__(self, token):
        intent.require(bool(token), 'existing GitHub credential is unavailable')
        self.token = token

    def __call__(self, method, path, body=None, missing=False):
        intent.require(path.startswith('repos/') and '\\' not in path and
                       not any(p == '..' for p in path.split('/')), 'invalid API route')
        request = urllib.request.Request('https://api.github.com/' + path,
            data=intent.canonical(body) if body is not None else None, method=method,
            headers={'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
                     'Content-Type': 'application/json', 'X-GitHub-Api-Version': '2026-03-10'})
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=45) as response:
                data = response.read(16 * LIMIT + 1)
            intent.require(len(data) <= 16 * LIMIT, 'GitHub response exceeds limit')
            return json.loads(data) if data else None
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            if missing and status == 404:
                return None
            raise APIError(status) from None
        except (OSError, urllib.error.URLError):
            raise APIError('transport') from None


class Journal:
    def __init__(self, api, repository, identity):
        intent.digest(identity)
        intent.create('v0.0.0-release', repository, '1')
        self.api, self.repository, self.identity = api, repository, identity
        self.base = 'repos/' + repository + '/git/'
        self.branch = PREFIX + identity

    def load(self):
        ref = self.api('GET', self.base + 'ref/heads/' + self.branch, missing=True)
        if ref is None:
            return None
        revision = intent.digest(ref['object']['sha'], 40)
        commit = self.api('GET', self.base + 'commits/' + revision)
        tree = self.api('GET', self.base + 'trees/' + commit['tree']['sha'])
        intent.require(not tree.get('truncated', False), 'journal tree truncated')
        files = {}
        for item in tree['tree']:
            intent.require(item['path'] in FILES and item['mode'] == '100644' and item['type'] == 'blob',
                           'journal contains an unexpected file')
            blob = self.api('GET', self.base + 'blobs/' + item['sha'])
            intent.require(blob.get('encoding') == 'base64', 'unsupported journal encoding')
            files[item['path']] = base64.b64decode(blob['content'].replace('\n', ''), validate=True)
            intent.record(files[item['path']])
        state = intent.record(files.pop('state.json'))
        intent.resume(state, state['version'], self.repository, state['mode'])
        intent.require(state['id'] == self.identity, 'wrong journal identity')
        if state['lock']:
            intent.require(intent.sha(files['lock.json']) == state['lock']['sha256'], 'journal lock bytes differ')
        if state['candidate']:
            intent.require(intent.sha(files['manifest.json']) == state['candidate']['manifest_sha256'],
                           'journal candidate bytes differ')
        return {'revision': revision, 'state': state, 'files': files}

    def save(self, state, files, expected=None):
        intent.require(set(files) <= FILES - {'state.json'}, 'unsupported journal file')
        intent.resume(state, state['version'], self.repository, state['mode'])
        intent.require(state['id'] == self.identity, 'wrong journal identity')
        entries = []
        for name, data in sorted(dict(files, **{'state.json': intent.canonical(state)}).items()):
            intent.record(data)
            blob = self.api('POST', self.base + 'blobs', {
                'encoding': 'base64', 'content': base64.b64encode(data).decode()})
            entries.append({'path': name, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})
        tree = self.api('POST', self.base + 'trees', {'tree': entries})
        commit = self.api('POST', self.base + 'commits', {
            'message': 'chore: checkpoint CNB release intent', 'tree': tree['sha'],
            'parents': [expected] if expected else []})
        try:
            if expected:
                self.api('PATCH', self.base + 'refs/heads/' + self.branch, {'sha': commit['sha'], 'force': False})
            else:
                self.api('POST', self.base + 'refs', {'ref': 'refs/heads/' + self.branch, 'sha': commit['sha']})
        except APIError as error:
            if error.status in (409, 422):
                raise JournalConflict(error.status) from None
            raise
        return commit['sha']


def reconcile(journal, observed):
    previous = journal.load()
    state = continuation.advance(previous['state'], observed)
    if state != previous['state']:
        journal.save(state, previous['files'], expected=previous['revision'])
    return state


def deliver(journal, dispatch):
    previous = journal.load()
    state = previous['state']
    effect = state['effect']
    if effect is None or state.get('delivery', {}).get('effect_id') == effect['id']:
        return False
    # Persist the claim before the side effect. A lost response is ambiguous;
    # reconciliation searches the exact request_id, never blindly redispatches.
    state['delivery'] = {'effect_id': effect['id'], 'status': 'claimed', 'claim_id': uuid.uuid4().hex}
    revision = journal.save(state, previous['files'], expected=previous['revision'])
    receipt = dispatch(effect)
    run_id = receipt.get('workflow_run_id') if isinstance(receipt, dict) else None
    intent.require(type(run_id) is int and run_id > 0, 'dispatch receipt unavailable; reconcile request_id')
    state['delivery'].update(status='dispatched', run_id=str(run_id))
    journal.save(state, previous['files'], expected=revision)
    return True


def content(api, repository, path, source, missing=False):
    intent.digest(source, 40)
    intent.file_map({path: '0' * 64})
    row = api('GET', 'repos/' + repository + '/contents/' + path + '?ref=' + source, missing=missing)
    if row is None:
        return None
    intent.require(row.get('type') == 'file' and row.get('encoding') == 'base64' and row.get('size', LIMIT + 1) <= LIMIT,
                   'source must be a bounded regular file')
    return base64.b64decode(row['content'].replace('\n', ''), validate=True)


def observe(api, state, e2e_api=None):
    e2e_api = e2e_api or api
    repos = {'rainbond': state['repository'], 'console': 'goodrain/rainbond-console',
             'ui': 'goodrain/rainbond-ui', 'operator': 'goodrain/rainbond-operator'}
    mains = {role: api('GET', 'repos/' + repo + '/commits/main')['sha'] for role, repo in repos.items()}
    reviews, files = {}, {}
    for role in ('rainbond', 'console'):
        number = state['candidate']['reviews'][role]
        if number:
            pr = api('GET', 'repos/' + repos[role] + '/pulls/' + str(number))
            intent.require(pr['base']['repo']['full_name'] == repos[role] and pr['base']['ref'] == 'main'
                           and pr['head']['ref'] == 'codex/cnb-release-' + state['version'], 'unexpected preparation PR')
            reviews[role] = 'merged' if pr['merged'] else pr['state']
        else:
            reviews[role] = 'merged'
        files[role] = {path: intent.sha(content(api, repos[role], path, mains[role]))
                       for path in state['candidate']['files'][role]}
    pins = state.get('reviewed_private_sources', {})
    e2e_source = state.get('e2e_workflow_source')
    existing_source = (state.get('e2e') or {}).get('run', {}).get('head_sha')
    active = state.get('effect') or {}
    if not existing_source and active.get('kind') == 'e2e':
        existing_source = active.get('inputs', {}).get('workflow_source')
    if not e2e_source:
        reviewed = pins.get('e2e_head_sha') or os.environ.get('REVIEWED_E2E_HEAD_SHA')
        number = pins.get('e2e_pr') or os.environ.get('REVIEWED_E2E_PR')
        if reviewed or number:
            intent.digest(reviewed, 40)
            intent.require(isinstance(number, str) and re.fullmatch('[1-9][0-9]*', number), 'reviewed E2E PR required')
            pr = e2e_api('GET', 'repos/' + continuation.E2E_REPOSITORY + '/pulls/' + number)
            intent.require(pr.get('merged') is True and pr.get('head', {}).get('sha') == reviewed and
                           pr.get('base', {}).get('ref') == 'main' and
                           pr['base'].get('repo', {}).get('full_name') == continuation.E2E_REPOSITORY,
                           'reviewed E2E change must be merged before its source is read')
            e2e_source = pr.get('merge_commit_sha')
            intent.require(not existing_source or existing_source == e2e_source, 'existing E2E binding differs from reviewed merge')
        else:
            e2e_source = existing_source or e2e_api('GET', 'repos/' + continuation.E2E_REPOSITORY + '/commits/main')['sha']
    intent.digest(e2e_source, 40)
    raw = content(e2e_api, continuation.E2E_REPOSITORY, 'hack/release-continuation.json', e2e_source, missing=True)
    contract = intent.record(raw) if raw else None
    if contract:
        contract['source'] = e2e_source
    result = {'mains': mains, 'reviews': reviews, 'files': files, 'e2e_contract': contract}
    if state['e2e'] is not None:
        rows = e2e_api('GET', 'repos/' + continuation.E2E_REPOSITORY +
                       '/actions/workflows/prerelease.yml/runs?branch=main&status=completed&per_page=1')['workflow_runs']
        result['latest_e2e_run'] = {'id': str(rows[0]['id']), 'attempt': rows[0]['run_attempt']} if rows else None
    return result


def find_run(api, state):
    item = state.get('effect')
    if not item or item['kind'] != 'e2e':
        return None
    matches = []
    delivery = state.get('delivery', {})
    if delivery.get('effect_id') == item['id'] and delivery.get('run_id'):
        run_id = delivery['run_id']
        intent.require(isinstance(run_id, str) and re.fullmatch('[1-9][0-9]*', run_id), 'invalid dispatch run receipt')
        matches = [api('GET', 'repos/' + continuation.E2E_REPOSITORY + '/actions/runs/' + run_id)]
    else:
        for page in range(1, 11):
            rows = api('GET', 'repos/' + continuation.E2E_REPOSITORY +
                       '/actions/workflows/prerelease.yml/runs?event=workflow_dispatch&per_page=100&page=' + str(page))['workflow_runs']
            matches.extend(row for row in rows if row.get('display_title') == 'cnb-e2e ' + item['id'])
            if len(rows) < 100:
                break
    intent.require(len(matches) <= 1, 'multiple E2E runs for one request; explicit reconciliation required')
    if not matches:
        return None
    run = matches[0]
    intent.require(run.get('display_title') == 'cnb-e2e ' + item['id'] and
                   run.get('head_sha') == item['inputs']['workflow_source'] and
                   run.get('path', '').split('@')[0] == continuation.E2E_WORKFLOW and
                   run.get('event') == 'workflow_dispatch' and
                   run.get('repository', {}).get('full_name') == continuation.E2E_REPOSITORY,
                   'correlated E2E workflow source differs')
    return run


def read_proof(run, token):
    # gh handles GitHub's authenticated log redirect. Capture logs privately;
    # only the bounded AP machine record crosses this boundary.
    run_id = str(run['id'])
    intent.require(re.fullmatch('[1-9][0-9]*', run_id), 'invalid E2E run id')
    with tempfile.TemporaryDirectory(prefix='cnb-e2e-proof-') as directory:
        path = Path(directory) / 'run.log'
        with path.open('wb') as output:
            subprocess.run(['gh', 'run', 'view', run_id, '--repo', continuation.E2E_REPOSITORY,
                            '--attempt', str(run['run_attempt']), '--log'],
                           env=dict({key: value for key, value in os.environ.items()
                                     if key in ('PATH', 'HOME', 'LANG')}, GH_TOKEN=token),
                           stdout=output, stderr=subprocess.DEVNULL, timeout=180, check=True)
        intent.require(path.stat().st_size <= 128 * 1024 * 1024, 'E2E log exceeds size limit')
        matches = set()
        with path.open() as source:
            for line in source:
                if 'CNB-E2E-RESULT-AP: ' in line:
                    value = line.split('CNB-E2E-RESULT-AP: ', 1)[1].strip()
                    intent.require(len(value) <= LIMIT, 'E2E proof exceeds size limit')
                    matches.add(value)
        intent.require(len(matches) == 1, 'expected one unique post-restoration E2E proof')
        proof = intent.record(decode(matches.pop()))
    proof['run'] = {'id': run_id, 'attempt': run['run_attempt'], 'event': run['event'],
                    'status': run['status'], 'conclusion': run['conclusion'],
                    'repository': run['repository']['full_name'],
                    'path': run['path'].split('@')[0], 'head_sha': run['head_sha']}
    return proof


def verify_current_e2e(api, state):
    proof = state['e2e']['run']
    intent.require(isinstance(proof['id'], str) and re.fullmatch('[1-9][0-9]*', proof['id']), 'invalid E2E run')
    run = api('GET', 'repos/' + continuation.E2E_REPOSITORY + '/actions/runs/' + proof['id'])
    intent.require(run.get('run_attempt') == proof['attempt'] and
                   run.get('status') == 'completed' and run.get('conclusion') == 'success' and
                   run.get('head_sha') == proof['head_sha'] and
                   run.get('event') == 'workflow_dispatch' and
                   run.get('repository', {}).get('full_name') == continuation.E2E_REPOSITORY and
                   run.get('path', '').split('@')[0] == continuation.E2E_WORKFLOW,
                   'E2E run was rerun, changed or failed after the saved proof')


def dispatch(api, state, effect):
    kind = effect['kind']
    intent.require(kind in ('e2e', 'release'), 'prepare is called by the original reusable workflow')
    if kind == 'e2e':
        repo, workflow = continuation.E2E_REPOSITORY, 'prerelease.yml'
        inputs = dict(effect['inputs'])
        source = inputs.pop('workflow_source')
        if state.get('reviewed_private_sources'):
            intent.require(state.get('e2e_workflow_source') == source, 'E2E dispatch must use the intent locked source')
            current = api('GET', 'repos/' + repo + '/commits/main')['sha']
            intent.require(current == source, 'E2E main moved after the reviewed source was locked; dispatch withheld')
        context = {key: inputs.pop(key) for key in ('manifest_sha256', 'lock_sha256', 'binding_sha256')}
        inputs['release_context'] = encode(intent.canonical(context))
        inputs.update(request_id=effect['id'], dev_tag='dev-cnb-' + effect['id'][:20])
        # workflow_dispatch documents branch/tag refs. The observer verifies
        # that the actual run's head_sha is exactly the expected workflow source.
        ref = 'main'
    else:
        intent.require(state['mode'] == 'production', 'test mode cannot resume formal publication')
        repo, workflow, ref = state['repository'], 'release.yml', 'main'
        inputs = {'version': state['version'], 'notes': state['notes'], 'mode': state['mode'],
                  'continuation_id': state['id']}
    inputs = {key: str(value).lower() if type(value) is bool else str(value) for key, value in inputs.items()}
    return api('POST', 'repos/' + repo + '/actions/workflows/' + workflow + '/dispatches',
               {'ref': ref, 'inputs': inputs, 'return_run_details': True})


def acceptance(folder):
    # Executable local scenario; explicitly not a native/GHA/E2E success claim.
    from release_intent_test import fixture, prepared, observation, e2e_result
    from release_entry_test import MemoryAPI
    api = MemoryAPI()
    state, lock, manifest = fixture()
    state = prepared(state, lock, manifest)
    journal = Journal(api, state['repository'], state['id'])
    journal.save(state, {'lock.json': lock, 'manifest.json': manifest})
    observed = observation(state)
    observed['reviews']['console'] = 'open'
    reconcile(journal, observed)
    observed['reviews']['console'] = 'merged'
    running = reconcile(journal, observed)
    deliver(journal, lambda e: {'workflow_run_id': 200})
    duplicate = not deliver(journal, lambda e: {'workflow_run_id': 201})
    observed['e2e'] = e2e_result(running)
    result = reconcile(journal, observed)
    folder.mkdir(parents=True, exist_ok=True)
    report = {'schema_version': 1, 'phase': result['phase'], 'formal_publication': False,
              'duplicate_dispatch_prevented': duplicate, 'evidence_kind': 'local-simulated-effects',
              'lock_sha256': intent.sha(lock), 'manifest_sha256': intent.sha(manifest),
              'binding_sha256': result['binding_sha256'], 'api_calls': len(api.calls)}
    (folder / 'acceptance.json').write_bytes(intent.canonical(report))
    return report



def scan_audit(journal, state, row):
    """Add only diagnostic state, preserving current sources and outbox claims."""
    if journal is None or state is None:
        row['audit_saved'] = False
        return
    try:
        latest = journal.load()
        if latest is None or any(latest['state'].get(k) != state.get(k)
                                 for k in ('binding_sha256', 'candidate', 'effect')):
            row.update(audit_saved=False, audit_error='state_changed')
            return
        audit = {k: v for k, v in row.items() if k not in ('audit_saved', 'audit_error')}
        current = latest['state']
        if current.get('last_scan') != audit:
            current['last_scan'] = audit
            journal.save(current, latest['files'], expected=latest['revision'])
        row['audit_saved'] = True
    except JournalConflict:
        row.update(audit_saved=False, audit_error='journal_conflict')
    except (APIError, ValueError, KeyError, OSError):
        row.update(audit_saved=False, audit_error='audit_unavailable')


def scan_error(error, stage):
    # Do not persist arbitrary exception text, URLs, log contents or credentials.
    row = {'status': 'blocked', 'stage': stage, 'code': 'validation', 'error_type': type(error).__name__}
    if isinstance(error, ScanFailure):
        row.update(status='failed', code=error.code)
        run = error.run
        if re.fullmatch('[1-9][0-9]*', str(run.get('id', ''))): row['run_id'] = str(run['id'])
        if type(run.get('run_attempt')) is int: row['run_attempt'] = run['run_attempt']
        conclusion = run.get('conclusion')
        row['conclusion'] = conclusion if conclusion in ('failure', 'cancelled', 'timed_out', 'action_required', 'neutral', 'skipped', 'stale', 'startup_failure') else 'unknown'
    elif isinstance(error, JournalConflict):
        row['code'] = 'journal_conflict'
    elif isinstance(error, APIError):
        row.update(code='github_api', http_status=error.status)
    elif isinstance(error, subprocess.SubprocessError):
        row['code'] = 'evidence_command'
    elif isinstance(error, KeyError):
        row['code'] = 'input_schema'
    elif isinstance(error, OSError):
        row['code'] = 'evidence_io'
    else:
        row['code'] = {
            'source review closed without merge': 'review_closed',
            'merged files differ from final candidate bytes': 'candidate_changed',
            'E2E input, result or restoration mismatch': 'e2e_proof_rejected',
            'E2E workflow run mismatch': 'e2e_run_mismatch',
            'E2E run was rerun, changed or failed after the saved proof': 'e2e_run_changed',
            'configured E2E_READ_TOKEN is missing; fixed private E2E source read remains blocked': 'e2e_credential_missing',
        }.get(str(error), 'validation')
    return row


def scan_intents(api, repository):
    refs = api('GET', 'repos/' + repository + '/git/matching-refs/heads/' + PREFIX)
    report = {'schema_version': 1, 'processed': 0, 'failed': 0, 'skipped': 0, 'intents': []}
    for ref in refs:
        journal = None
        state = None
        identity = 'invalid_ref'
        stage = 'journal_load'
        try:
            identity = ref['ref'].removeprefix('refs/heads/' + PREFIX)
            intent.digest(identity)
            journal = Journal(api, repository, identity)
            previous = journal.load()
            intent.require(previous is not None, 'release journal is missing')
            state = previous['state']
            if state['phase'] in ('test_verified', 'formal_handoff') or not state['candidate']:
                report['skipped'] += 1
                report['intents'].append({'intent_id': identity, 'status': 'skipped', 'phase': state['phase']})
                continue
            stage = 'formal_run'
            delivery = state.get('delivery', {})
            if (state.get('effect') and state['effect']['kind'] == 'release' and
                    delivery.get('effect_id') == state['effect']['id'] and delivery.get('run_id')):
                run = api('GET', 'repos/' + repository + '/actions/runs/' + delivery['run_id'])
                if run.get('status') == 'completed' and run.get('conclusion') == 'success':
                    intent.require(run.get('path', '').split('@')[0] == '.github/workflows/release.yml' and
                                   run.get('repository', {}).get('full_name') == repository and
                                   run.get('event') == 'workflow_dispatch', 'unexpected formal continuation run')
                    state.update(phase='formal_handoff', effect=None)
                    journal.save(state, previous['files'], expected=previous['revision'])
                elif run.get('status') != 'completed':
                    report['processed'] += 1
                    report['intents'].append({'intent_id': identity, 'status': 'waiting', 'phase': state['phase']})
                    continue
            if state['phase'] != 'formal_handoff':
                stage = 'observe'
                stage = 'e2e_authority'
                _, dedicated = e2e_credential(os.environ)
                e2e_api = API(dedicated)
                stage = 'observe'
                observed = observe(api, state, e2e_api=e2e_api)
                stage = 'reconcile'
                state = reconcile(journal, observed)
                if state['effect'] and state['effect']['kind'] == 'e2e':
                    stage = 'e2e_run'
                    run = find_run(e2e_api, state)
                    if run and run['status'] == 'completed':
                        if run['conclusion'] != 'success':
                            raise ScanFailure('e2e_failed', run)
                        stage = 'e2e_proof'
                        observed['e2e'] = read_proof(run, dedicated)
                        state = reconcile(journal, observed)
                    elif run is None:
                        stage = 'e2e_dispatch'
                        deliver(journal, lambda e: dispatch(e2e_api, state, e))
                if state['effect'] and state['effect']['kind'] == 'release':
                    stage = 'formal_dispatch'
                    verify_current_e2e(e2e_api, state)
                    deliver(journal, lambda e: dispatch(api, state, e))
            row = {'intent_id': identity, 'status': 'processed', 'phase': state['phase'], 'stage': 'done'}
            scan_audit(journal, state, row)
            if row.get('audit_saved') is False:
                row.update(status='blocked', code=row.get('audit_error', 'audit_unavailable'))
                report['failed'] += 1
            else:
                report['processed'] += 1
        except (ValueError, APIError, KeyError, OSError, subprocess.SubprocessError) as error:
            row = dict(scan_error(error, stage), intent_id=identity if re.fullmatch('[0-9a-f]{64}', identity) else 'invalid_ref')
            if isinstance(error, JournalConflict):
                row.update(audit_saved=False, audit_error='journal_conflict')
            else:
                scan_audit(journal, state, row)
            report['failed'] += 1
        report['intents'].append(row)
    return report

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('acceptance', 'start', 'restore-lock', 'pin-lock', 'prepared', 'scan', 'gate'))
    parser.add_argument('--version')
    parser.add_argument('--mode', choices=('test', 'production'), default='production')
    parser.add_argument('--output', default='work/continuation-acceptance')
    parser.add_argument('--lock')
    parser.add_argument('--manifest')
    parser.add_argument('--platform-pr', default='0')
    parser.add_argument('--console-pr', default='0')
    args = parser.parse_args()
    if args.command == 'acceptance':
        print(json.dumps(acceptance(Path(args.output)), sort_keys=True))
        return
    repository = os.environ['GITHUB_REPOSITORY']
    api = API(os.environ.get('GH_TOKEN'))
    if args.command == 'scan':
        report = scan_intents(api, repository)
        output = Path(args.output) / 'scan.json'
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(intent.canonical(report))
        print('CNB-SCAN-RESULT: ' + json.dumps(report, sort_keys=True))
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as stream:
                for row in report['intents']:
                    stream.write(row['intent_id'] + ': ' + row['status'] + ' ' + row.get('code', row.get('phase', '')) + '\n')
        if report['failed']:
            raise ValueError('scan completed with ' + str(report['failed']) + ' blocked/failed intent(s); other intents were processed')
        return
    initial = intent.create(args.version, repository, os.environ['GITHUB_RUN_ID'], mode=args.mode,
                            notes=os.environ.get('RELEASE_NOTES', ''), source=os.environ['GITHUB_SHA'])
    pins = {key: os.environ[name] for key, name in (
        ('roi_source_sha', 'REVIEWED_ROI_SOURCE_SHA'), ('e2e_head_sha', 'REVIEWED_E2E_HEAD_SHA'),
        ('e2e_pr', 'REVIEWED_E2E_PR')) if os.environ.get(name)}
    if pins:
        for key in ('roi_source_sha', 'e2e_head_sha'):
            if key in pins: intent.digest(pins[key], 40)
        initial['reviewed_private_sources'] = pins
    journal = Journal(api, repository, initial['id'])
    previous = journal.load()
    if args.command == 'start':
        if previous is None:
            journal.save(initial, {})
            state = initial
        else:
            state = intent.resume(previous['state'], args.version, repository, args.mode)
            if pins:
                intent.require(state.get('reviewed_private_sources') in (None, pins), 'same intent reviewed source pins are immutable')
                if not state.get('reviewed_private_sources'):
                    state['reviewed_private_sources'] = pins
                    journal.save(state, previous['files'], expected=previous['revision'])
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write('prepare=' + ('false' if state['candidate'] else 'true') + '\n')
            output.write('intent_id=' + state['id'] + '\n')
        return
    intent.require(previous is not None, 'original release intent is missing')
    state, files = previous['state'], previous['files']
    if args.command == 'restore-lock':
        state = intent.resume(state, args.version, repository, args.mode)
        intent.require(state['candidate'] is None, 'intent already has a finalized candidate; resume its continuation instead')
        if state['lock']:
            Path(args.lock).write_bytes(files['lock.json'])
        return
    if args.command == 'pin-lock':
        lock = Path(args.lock).read_bytes()
        state = intent.pin_lock(state, lock)
        files['lock.json'] = lock
    elif args.command == 'prepared':
        lock, manifest = Path(args.lock).read_bytes(), Path(args.manifest).read_bytes()
        def number(value):
            intent.require(re.fullmatch('[0-9]+', value or '0'), 'invalid PR number')
            return int(value or '0')
        state = intent.prepared(state, lock, manifest, {'rainbond': number(args.platform_pr), 'console': number(args.console_pr)},
                                {'id': os.environ['GITHUB_RUN_ID'], 'attempt': int(os.environ['GITHUB_RUN_ATTEMPT']),
                                 'source': os.environ['GITHUB_SHA']})
        files.update({'lock.json': lock, 'manifest.json': manifest})
    else:
        intent.resume(state, args.version, repository, args.mode)
        intent.require(os.environ.get('CONTINUATION_ID') == state['id'], 'release must be resumed by its original intent')
        _, dedicated = e2e_credential(os.environ)
        e2e_api = API(dedicated)
        state = continuation.advance(state, observe(api, state, e2e_api=e2e_api))
        intent.require(state['e2e'] is not None, 'exact full E2E including restoration has not completed')
        verify_current_e2e(e2e_api, state)
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            for role, source in state['sources'].items():
                output.write(role + '=' + source + '\n')
            output.write('self=' + state['sources']['rainbond'] + '\n')
            producer = {'schema_version': 1, 'kind': 'rainbond-release-context',
                        'journal_commit': previous['revision'], 'release': state['version'],
                        'intent_id': state['id'], 'binding_sha256': state['binding_sha256'],
                        'origin_run_id': state['origin_run_id'], 'mode': state['mode'], 'version': state['version'],
                        'online_manifest_sha256': state['candidate']['manifest_sha256'],
                        'lock_sha256': state['lock']['sha256'], 'snapshot': state['lock']['snapshot'],
                        'sources': {owner: state['sources'][role] for owner, role in
                                    [('rainbond', 'rainbond'), ('rainbond-console', 'console'),
                                     ('rainbond-ui', 'ui'), ('rainbond-operator', 'operator')]}}
            if state.get('release_source_assets'):
                producer['source_assets'] = state['release_source_assets']
            if state.get('online_gate_ref'):
                producer['online_gate_ref'] = state['online_gate_ref']
            output.write('producer_context_ap=' + encode(intent.canonical(producer)) + '\n')
        return
    journal.save(state, files, expected=previous['revision'])


if __name__ == '__main__':
    try:
        main()
    except (ValueError, APIError) as error:
        raise SystemExit(str(error)) from None
