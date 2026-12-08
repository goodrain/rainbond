"""Run fixed private-source checks without exposing compiler or loader output."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
from offline_inputs import source_environment


UPGRADE_OPERATIONS=frozenset(('bootstrap','createSourceComponent','git-fixture-transport','runCheck',
    'first-build-settings-get','finalize-source-component','UI-build-settings','UI-assert-build-settings',
    'UI-save-build-envs','actual-build-and-run','actual-build-request','actual-build-result',
    'actual-runtime-ready','actual-runtime-http','actual-stop','actual-stopped',
    'official-console-update-five-roles','candidate-console-version','candidate-image-verification',
    'candidate-catalog','administrator-policy','fresh-default-create','result-complete'))
UPGRADE_COMPONENTS=frozenset(('java-existing','java-default-origin','python-existing','golang-existing',
    'php-existing','nodejs-existing','node-old','node-project-hard','dotnet-existing','node-after-upgrade'))


def upgrade_progress(path):
    try:
        if path.is_symlink() or not path.is_file():return None
        with path.open('rb')as stream:raw=stream.read(1025)
        if len(raw)>1024:return None
        value=json.loads(raw)
        if not isinstance(value,dict) or value.get('phase')not in ('before','after','after-new','upgrade'):return None
        if value.get('operation')not in UPGRADE_OPERATIONS:return None
        if value.get('component')is not None and value['component']not in UPGRADE_COMPONENTS:return None
        return {key:value[key]for key in ('phase','operation','component')if key in value}
    except (OSError,ValueError,TypeError):return None


def observe_upgrade(path,stop):
    started=time.monotonic();changed=started;printed=0;previous=None
    while True:
        value=upgrade_progress(path);now=time.monotonic()
        if value is not None:
            if value!=previous:changed=now
            if value!=previous or now-printed>=60:
                print('isolated-upgrade-progress: '+json.dumps({**value,'elapsed_seconds':int(now-started),
                    'phase_elapsed_seconds':int(now-changed)},sort_keys=True),flush=True)
                previous=value;printed=now
        if stop.wait(1):return


def protected_call(argv,cwd,environment,timeout,progress_path=None):
    # TemporaryFile is unlinked, closes on failure, and is never an artifact.
    # Even reporter initialization errors may contain private source frames.
    with tempfile.TemporaryFile(dir=environment['RUNNER_TEMP'])as diagnostics:
        stop=threading.Event();observer=None
        if progress_path is not None:
            observer=threading.Thread(target=observe_upgrade,args=(progress_path,stop),daemon=True);observer.start()
        try:
            result=subprocess.run(argv,cwd=cwd,env=source_environment(environment),stdin=subprocess.DEVNULL,
                stdout=diagnostics,stderr=subprocess.STDOUT,timeout=timeout)
        except (OSError,subprocess.SubprocessError):
            raise RuntimeError('private source command failed; raw diagnostics suppressed')from None
        finally:
            stop.set()
            if observer is not None:observer.join(timeout=2)
        if result.returncode:
            raise RuntimeError('private source command failed; raw diagnostics suppressed')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=('go-helpers','upgrade-test'));args=parser.parse_args();env=dict(os.environ)
    if env.get('RUNNER_ENVIRONMENT')!='github-hosted' or env.get('GITHUB_REPOSITORY')!='goodrain/rainbond':
        raise SystemExit('private source checks require the official disposable hosted runner')
    root=Path(__file__).resolve().parents[2];target=Path(env['RUNNER_TEMP'])
    if args.mode=='go-helpers':
        for output,source in [('verify-cnb','verify_cnb.go'),('render-check','render_chart.go')]:
            protected_call(['go','build','-mod=readonly','-trimpath','-o',str(target/output),str(root/'hack/cnb-release'/source)],
                           root/'.acceptance-roi',env,1800)
    else:
        protected_call(['pnpm','exec','playwright','test','--config','harness/playwright.config.mjs'],
                       root/'hack/upgrade-validation',env,4*60*60+30,
                       progress_path=root/'hack/upgrade-validation/evidence/progress.json')
    print('private source checks: '+args.mode+' passed')


if __name__=='__main__':
    try:main()
    except RuntimeError:raise SystemExit('private source checks failed; use bounded phase and proof artifacts')from None
