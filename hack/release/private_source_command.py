"""Run fixed private-source checks without exposing compiler or loader output."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
from offline_inputs import source_environment


def protected_call(argv,cwd,environment,timeout):
    # TemporaryFile is unlinked, closes on failure, and is never an artifact.
    # Even reporter initialization errors may contain private source frames.
    with tempfile.TemporaryFile(dir=environment['RUNNER_TEMP'])as diagnostics:
        try:
            result=subprocess.run(argv,cwd=cwd,env=source_environment(environment),stdin=subprocess.DEVNULL,
                stdout=diagnostics,stderr=subprocess.STDOUT,timeout=timeout)
        except (OSError,subprocess.SubprocessError):
            raise RuntimeError('private source command failed; raw diagnostics suppressed')from None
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
                       root/'hack/upgrade-validation',env,4*60*60+30)
    print('private source checks: '+args.mode+' passed')


if __name__=='__main__':
    try:main()
    except RuntimeError:raise SystemExit('private source checks failed; use bounded phase and proof artifacts')from None
