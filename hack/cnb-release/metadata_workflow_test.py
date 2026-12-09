import copy
import json
from pathlib import Path
import subprocess
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
UPLOAD = 'ea165f8d65b6e75b540449e92b4886f43607fa02'
JAVASCRIPT = 'actions/github-script@60a0d83039c74a4aee543508d2ffcb1c3799cdea9'
SAFE_PATHS = {
    '${{ runner.temp }}/cnb-server-ready-upload.json',
    '${{ runner.temp }}/cnb-server-ready/tools/tosutil/source.json',
    '${{ runner.temp }}/cnb-server-ready/tools/tosutil/transfer.json',
    '${{ runner.temp }}/cnb-server-ready/tools/tosutil/receipt.json',
    '${{ runner.temp }}/cnb-server-ready/handoff-receipts/*.json',
}


def document():
    return yaml.safe_load((ROOT / '.github/workflows/prepare-cnb-release.yml').read_text())


def captured_call(script):
    # Execute the actual action body with only path and a recording child stub.
    # The process/env are synthetic; no real command or credential is inherited.
    harness = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const script = fs.readFileSync(0, 'utf8');
const calls = [];
const env = {RUNNER_TEMP:'/fixture/tmp', GITHUB_WORKSPACE:'/fixture/workspace',
             PATH:'/fixture/bin', TOS_PREFIX:'tos://fixture/cnb'};
const child = {execFileSync: (file, argv, options) => {
  calls.push({file, argv, cwd:options.cwd, timeout:options.timeout,
              stdio:options.stdio, shell:!!options.shell, sameEnv:options.env===env});
}};
vm.runInNewContext(script, {process:{env,execPath:'/fixture/node/bin/node'}, require:(name)=> {
  if (name==='node:path') return path;
  if (name==='node:child_process') return child;
  throw Error('unexpected module');
}}, {timeout:1000});
process.stdout.write(JSON.stringify(calls));
"""
    result = subprocess.run(['node', '-e', harness], input=script, text=True, capture_output=True, timeout=5)
    if result.returncode:
        raise AssertionError('metadata JavaScript did not execute safely')
    return json.loads(result.stdout)


class MetadataWorkflowTests(unittest.TestCase):
    def check(self, workflow):
        steps = workflow['jobs']['finalize']['steps']
        action = next(s for s in steps if s.get('name') == 'Publish only verified readiness metadata through the server relay')
        self.assertEqual(action.get('uses'), JAVASCRIPT)
        self.assertEqual(action['if'], "inputs.delivery == 'offline'")
        self.assertNotIn('run', action)
        self.assertNotIn('working-directory', action)
        self.assertFalse(action.get('continue-on-error', False))
        self.assertEqual(action['timeout-minutes'], 45)
        bundle = next(s for s in steps if s.get('with', {}).get('repository') == 'actions/upload-artifact')
        self.assertLess(steps.index(bundle), steps.index(action))
        self.assertEqual(bundle['if'], action['if'])
        self.assertEqual(bundle['with']['ref'], UPLOAD)
        self.assertEqual(bundle['with']['path'], '.cnb-upload-artifact')
        self.assertFalse(bundle['with']['persist-credentials'])
        calls = captured_call(action['with']['script'])
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call['file'], 'python3')
        self.assertEqual(call['argv'][:2], ['hack/cnb-release/relay.py', 'metadata'])
        self.assertEqual(call['cwd'], '/fixture/workspace/rainbond')
        self.assertFalse(call['shell'])
        self.assertTrue(call['sameEnv'])
        self.assertEqual(call['stdio'], 'inherit')
        self.assertEqual(call['timeout'], 2520000)
        args = call['argv'][2:]
        self.assertEqual(len(args) % 2, 0)
        options = dict(zip(args[::2], args[1::2]))
        self.assertEqual(len(options) * 2, len(args))
        self.assertEqual(options, {
            '--lock': 'hack/cnb-release/lock.json', '--manifest': 'hack/cnb-release/cnb-release.json',
            '--kind': 'metadata', '--architecture': 'all', '--repo': '.', '--console': '../console',
            '--work-dir': '/fixture/tmp/cnb-server-ready', '--output': '/fixture/tmp/cnb-server-ready-upload.json',
            '--tos-prefix': 'tos://fixture/cnb', '--tosutil': '/fixture/tmp/tosutil',
            '--artifact-upload-action': '/fixture/workspace/.cnb-upload-artifact/dist/upload/index.js',
            '--handoff-max-artifacts': '2', '--handoff-timeout-seconds': '2400',
        })
        return steps, action

    def test_actual_metadata_argv_has_runtime_grant_bundle_cwd_and_bounded_session(self):
        self.check(document())

    def test_existing_secret_bindings_and_metadata_permissions_are_kept(self):
        steps, action = self.check(document())
        for field in ('HOST', 'PORT', 'USER', 'PASSWORD', 'HOST_KEY'):
            self.assertEqual(action['env']['CNB_TRANSFER_SSH_' + field], '${{ secrets.CNB_TRANSFER_SSH_' + field + ' }}')
        self.assertEqual(action['env']['GH_TOKEN'], '${{ github.token }}')
        for name in ('TOS_ACCESS_KEY', 'TOS_SECRET_KEY', 'TOS_ENDPOINT', 'TOS_REGION', 'TOS_PREFIX', 'TOSUTIL_URL', 'TOSUTIL_SHA256'):
            self.assertIn(name, action['env'])
        self.assertEqual(document()['jobs']['finalize']['permissions']['actions'], 'write')

    def test_receipt_artifact_contains_only_explicit_safe_paths(self):
        steps, _ = self.check(document())
        proof = next(s for s in steps if s.get('name') == 'Preserve offline metadata tool and handoff receipts')
        self.assertEqual(proof['uses'], 'actions/upload-artifact@' + UPLOAD)
        self.assertEqual(proof['if'], "always() && inputs.delivery == 'offline'")
        self.assertEqual(set(proof['with']['path'].splitlines()), SAFE_PATHS)
        self.assertNotIn('env', proof)
        self.assertNotIn('outputs', proof)

    def test_guard_rejects_missing_uploader_wrong_cwd_budget_and_action(self):
        original = document()
        for kind in ('action', 'bundle', 'cwd', 'uploader', 'budget'):
            with self.subTest(kind=kind):
                changed = copy.deepcopy(original)
                steps = changed['jobs']['finalize']['steps']
                action = next(s for s in steps if s.get('name') == 'Publish only verified readiness metadata through the server relay')
                if kind == 'action': action['uses'] = 'actions/github-script@main'
                elif kind == 'bundle':
                    next(s for s in steps if s.get('with', {}).get('repository') == 'actions/upload-artifact')['with']['ref'] = 'main'
                elif kind == 'cwd': action['with']['script'] = action['with']['script'].replace("path.join(process.env.GITHUB_WORKSPACE, 'rainbond')", 'process.env.GITHUB_WORKSPACE')
                elif kind == 'uploader': action['with']['script'] = action['with']['script'].replace("'--artifact-upload-action'", "'--missing-uploader'")
                else: action['with']['script'] = action['with']['script'].replace("'--handoff-timeout-seconds', '2400'", "'--handoff-timeout-seconds', '21600'")
                with self.assertRaises(AssertionError): self.check(changed)


if __name__ == '__main__':
    unittest.main()
