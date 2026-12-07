#!/usr/bin/env python3
"""Deterministic release continuation, consuming authenticated observations.

An effect is a durable outbox item, never an instruction to publish a Release.
The adapter must persist the next state before dispatch and reconcile ambiguous
dispatches by request_id. Missing evidence remains blocked.
"""
import copy

from release_intent import canonical, digest, require, sha

ROLES = {'rainbond', 'console', 'ui', 'operator'}
E2E_REPOSITORY = 'goodrain/rainbond-e2e-tests'
E2E_WORKFLOW = '.github/workflows/prerelease.yml'


def effect(state, kind, inputs):
    key = sha(canonical([state['id'], kind, inputs]))
    return {'id': key, 'kind': kind, 'inputs': inputs}


def valid_contract(contract):
    if not isinstance(contract, dict):
        return False
    required = ('exact_commits', 'request_correlation', 'restoration_required', 'manifest_binding')
    if not (contract.get('schema_version') == 2 and contract.get('request_context') == 'gzip-ap-v1' and
            contract.get('repository') == E2E_REPOSITORY and
            contract.get('workflow') == E2E_WORKFLOW and
            contract.get('environment') == 'e2e-shared-env' and
            all(contract.get(key) is True for key in required)):
        return False
    digest(contract.get('source'), 40)
    return True


def verify_e2e(state, proof, contract):
    expected = {
        'schema_version': 1, 'request_id': state['effect']['id'],
        'binding_sha256': state['binding_sha256'],
        'manifest_sha256': state['candidate']['manifest_sha256'],
        'lock_sha256': state['lock']['sha256'],
        'sources': {role: state['sources'][role] for role in ('rainbond', 'console', 'ui')},
        'suite': 'full', 'test_cmd': 'pnpm test:full', 'skip_region': False,
        'skip_console': False, 'keep': False, 'result': 'success',
        'restore': 'success', 'environment': 'e2e-shared-env',
        'suite_executed': True, 'test_exit_code': 0, 'restore_exit_code': 0, 'script_exit_code': 0,
    }
    require(all(type(proof.get(key)) is type(value) and proof[key] == value
                for key, value in expected.items()), 'E2E input, result or restoration mismatch')
    run = proof.get('run', {})
    expected_run = {'event': 'workflow_dispatch', 'status': 'completed', 'conclusion': 'success',
                    'repository': contract['repository'], 'path': contract['workflow'],
                    'head_sha': contract['source']}
    require(all(run.get(key) == value for key, value in expected_run.items()), 'E2E workflow run mismatch')
    require(isinstance(run.get('id'), str) and run['id'].isdigit() and int(run['id']) > 0 and
            type(run.get('attempt')) is int and run['attempt'] > 0, 'E2E run identity missing')
    digest(proof.get('image_proof_sha256'))


def advance(state, observed):
    result = copy.deepcopy(state)
    if not state['candidate']:
        inputs = {'version': state['version'], 'delivery': 'online', 'refresh': False,
                  'lock_sha256': state['lock']['sha256'] if state['lock'] else None}
        result.update(phase='preparing', effect=effect(state, 'prepare', inputs))
        return result
    reviews = observed.get('reviews', {})
    require(all(value in ('open', 'merged', 'closed') for value in reviews.values()), 'invalid review status')
    require('closed' not in reviews.values(), 'source review closed without merge')
    if any(reviews.get(role) != 'merged' for role in ('rainbond', 'console')):
        result.update(phase='review', effect=None)
        return result
    require(observed.get('files') == state['candidate']['files'], 'merged files differ from final candidate bytes')
    sources = observed.get('mains', {})
    require(set(sources) == ROLES, 'exact sources for four repositories required')
    for value in sources.values():
        digest(value, 40)
    contract = observed.get('e2e_contract')
    if not valid_contract(contract):
        result.update(phase='blocked_e2e_contract', effect=None, e2e=None)
        return result
    require(state.get('e2e_workflow_source') in (None, contract['source']), 'original intent E2E workflow source cannot change')
    result['e2e_workflow_source'] = contract['source']
    epoch = state.get('e2e_epoch')
    latest = observed.get('latest_e2e_run')
    if state['e2e'] is not None and 'latest_e2e_run' in observed:
        previous_run = state['e2e']['run']
        if latest != {'id': previous_run['id'], 'attempt': previous_run['attempt']}:
            epoch = sha(canonical(latest))
    binding = sha(canonical({'sources': sources, 'manifest': state['candidate']['manifest_sha256'],
                             'lock': state['lock']['sha256'], 'e2e_contract': contract, 'e2e_epoch': epoch}))
    if binding != state['binding_sha256']:
        result.update(sources=copy.deepcopy(sources), binding_sha256=binding, e2e=None, e2e_epoch=epoch)
        inputs = {role + '_branch': sources[role] for role in ('rainbond', 'console', 'ui')}
        inputs.update(manifest_sha256=state['candidate']['manifest_sha256'], lock_sha256=state['lock']['sha256'],
                      binding_sha256=binding, test_cmd='pnpm test:full', skip_region=False,
                      skip_console=False, keep=False, workflow_source=contract['source'])
        result.update(phase='e2e', effect=effect(result, 'e2e', inputs))
        return result
    if state['e2e'] is None:
        proof = observed.get('e2e')
        if proof is None:
            return result
        verify_e2e(state, proof, contract)
        result['e2e'] = copy.deepcopy(proof)
    if state['mode'] == 'test':
        result.update(phase='test_verified', effect=None)
    else:
        result.update(phase='release_approvals', effect=effect(result, 'release', {
            'version': state['version'], 'intent_id': state['id'], 'binding_sha256': binding,
            'approvals': ['release-go', 'release-publish']}))
    return result
