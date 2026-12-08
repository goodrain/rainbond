import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import private_source_command as commands


class PrivateCommandTests(unittest.TestCase):
    def test_only_fixed_upgrade_phase_metadata_crosses_the_protected_output_boundary(self):
        marker='private-diagnostic-fixture';out=io.StringIO();seen=threading.Event()
        with tempfile.TemporaryDirectory()as d:
            progress=Path(d)/'progress.json';progress.write_text(json.dumps({'phase':'before','operation':'actual-runtime-ready','component':'java-existing','raw':marker}))
            original=commands.upgrade_progress
            def read(path):
                value=original(path);seen.set();return value
            def run(argv,**kwargs):
                kwargs['stdout'].write(marker.encode());self.assertTrue(seen.wait(2));return SimpleNamespace(returncode=1)
            with patch.object(commands,'upgrade_progress',side_effect=read),patch.object(commands.subprocess,'run',side_effect=run),contextlib.redirect_stdout(out):
                with self.assertRaises(RuntimeError):commands.protected_call(['pnpm','exec','playwright'],Path(d),{'RUNNER_TEMP':d},10,progress_path=progress)
        text=out.getvalue();self.assertIn('actual-runtime-ready',text);self.assertIn('elapsed_seconds',text);self.assertNotIn(marker,text)

    def test_unknown_oversized_and_symlink_progress_never_reaches_the_public_stream(self):
        with tempfile.TemporaryDirectory()as d:
            progress=Path(d)/'progress.json'
            for value in [{'phase':'before','operation':'private-output'}, {'phase':'before','operation':'runCheck','component':'private-output'}, {'phase':[],'operation':[]}]:
                progress.write_text(json.dumps(value));self.assertIsNone(commands.upgrade_progress(progress))
            progress.write_bytes(b'x'*1025);self.assertIsNone(commands.upgrade_progress(progress))
            link=Path(d)/'link.json';link.symlink_to(progress);self.assertIsNone(commands.upgrade_progress(link))

    # capability_id: rainbond.release.private-source-log-boundary
    def test_failed_private_compiler_output_never_reaches_public_streams_or_exception(self):
        marker=b'private-diagnostic-fixture';out=io.StringIO();err=io.StringIO()
        def run(argv,**kwargs):
            kwargs['stdout'].write(marker);return SimpleNamespace(returncode=1)
        with tempfile.TemporaryDirectory()as d,patch.object(commands.subprocess,'run',side_effect=run),contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            with self.assertRaisesRegex(RuntimeError,'private source command failed')as failure:
                commands.protected_call(['go','build'],Path(d),{'RUNNER_TEMP':d},10)
        self.assertNotIn(marker.decode(),out.getvalue()+err.getvalue()+str(failure.exception))

    def test_timeout_diagnostics_and_credentials_are_not_forwarded(self):
        marker='private-diagnostic-fixture';seen=[]
        def run(argv,**kwargs):
            seen.append(kwargs['env']);raise subprocess.TimeoutExpired(argv,10,output=marker,stderr=marker)
        with tempfile.TemporaryDirectory()as d,patch.object(commands.subprocess,'run',side_effect=run):
            with self.assertRaises(RuntimeError)as failure:
                commands.protected_call(['pnpm','exec','playwright'],Path(d),{'RUNNER_TEMP':d,'GH_TOKEN':'current-fixture','CROSS_REPO_RELEASE_TOKEN':'cross-fixture'},10)
        self.assertNotIn(marker,str(failure.exception));self.assertNotIn('GH_TOKEN',seen[0]);self.assertNotIn('CROSS_REPO_RELEASE_TOKEN',seen[0])

    def test_fixed_helper_builds_and_playwright_entry_are_guarded_and_token_free(self):
        with tempfile.TemporaryDirectory()as d:
            env={'RUNNER_ENVIRONMENT':'github-hosted','GITHUB_REPOSITORY':'goodrain/rainbond','RUNNER_TEMP':d}
            for mode,count in [('go-helpers',2),('upgrade-test',1)]:
                with self.subTest(mode=mode),patch.dict(os.environ,env,clear=True),patch('sys.argv',['private_source_command.py',mode]),patch.object(commands,'protected_call')as call:
                    commands.main();self.assertEqual(call.call_count,count)
            with patch.dict(os.environ,{},clear=True),patch('sys.argv',['private_source_command.py','go-helpers']),patch.object(commands,'protected_call')as call:
                with self.assertRaises(SystemExit):commands.main()
                call.assert_not_called()

    def test_public_workflows_wrap_every_private_compilation_or_playwright_command(self):
        import yaml
        root=Path(__file__).resolve().parents[2]
        acceptance=yaml.safe_load((root/'.github/workflows/offline-main-acceptance.yml').read_text())
        step=next(s for s in acceptance['jobs']['linux']['steps']if s.get('name')=='Build the actual SDK and Helm integration helpers')
        self.assertIn('private_source_command.py',step['run']);self.assertNotIn('go build',step['run'])
        upgrade=yaml.safe_load((root/'.github/workflows/cnb-upgrade-612-613.yml').read_text())
        step=next(s for s in upgrade['jobs']['upgrade']['steps']if s.get('name','').startswith('Baseline settings and builds'))
        self.assertIn('private_source_command.py upgrade-test',step['run']);self.assertNotIn('pnpm exec playwright',step['run'])


if __name__=='__main__':unittest.main()
