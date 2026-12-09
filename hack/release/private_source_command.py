"""Run fixed private-source checks without exposing compiler or loader output."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile


def source_environment(environment):
    # Private source commands never inherit GitHub credentials or injected Git headers/traces.
    names={'GH_TOKEN','GITHUB_TOKEN','CROSS_REPO_RELEASE_TOKEN','E2E_READ_TOKEN','GIT_ASKPASS','GIT_CURL_VERBOSE'}
    value={key:item for key,item in environment.items()if key not in names and not key.startswith(('GIT_CONFIG_','GIT_TRACE'))}
    value.update(GIT_TERMINAL_PROMPT='0',GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull)
    return value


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
    parser.add_argument('mode',choices=('upgrade-test',));args=parser.parse_args();env=dict(os.environ)
    if env.get('RUNNER_ENVIRONMENT')!='github-hosted' or env.get('GITHUB_REPOSITORY')!='goodrain/rainbond':
        raise SystemExit('private source checks require the official disposable hosted runner')
    root=Path(__file__).resolve().parents[2]
    protected_call(['pnpm','exec','playwright','test','--config','harness/playwright.config.mjs'],
                   root/'hack/upgrade-validation',env,4*60*60+30)
    print('private source checks: '+args.mode+' passed')


if __name__=='__main__':
    try:main()
    except RuntimeError:raise SystemExit('private source checks failed; use bounded phase and proof artifacts')from None
