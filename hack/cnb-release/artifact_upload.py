"""Explicit runner-only upload callback using a pinned official upload-artifact bundle.

No npm install or permanent credentials. The official bundle uses the current
job's short-lived artifact runtime grant. It never sees SSH/TOS/API credentials.
"""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile

import artifact_receive
import namespace
import ssh_transfer

ACTION_REVISION = 'ea165f8d65b6e75b540449e92b4886f43607fa02'
ACTION_SHA256 = '0165b8a75330f3228f2c7a234b4ff8a107b9139c2b519147f4c8e9fe99b262d8'
RUNTIME_KEYS = ('PATH','LANG','LC_ALL','ACTIONS_RUNTIME_TOKEN','ACTIONS_RESULTS_URL','ACTIONS_RUNTIME_URL',
                'GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','GITHUB_REPOSITORY','GITHUB_WORKSPACE','GITHUB_SERVER_URL',
                'RUNNER_TEMP','RUNNER_OS','RUNNER_ARCH','GITHUB_RETENTION_DAYS','GITHUB_ACTIONS')
require = artifact_receive.require


@artifact_receive.guarded('upload')
def action_upload(name, stage, environment, action_path):
    require(isinstance(name,str) and re.fullmatch(r'cnb-handoff-[1-9][0-9]*[.][1-9][0-9]*-[0-9a-f]{64}',name))
    source = ssh_transfer.read(action_path,8*1024**2)
    require(hashlib.sha256(source).hexdigest() == ACTION_SHA256)
    stage = namespace.unlinked(stage)
    require(stage.is_dir())
    files=list(stage.iterdir())
    require(0 < len(files) <= artifact_receive.MAX_FILES)
    for file in files:
        namespace.regular(file,artifact_receive.MAX_BATCH)
        require(artifact_receive.HEX.fullmatch(file.name) and namespace.sha(file) == file.name)
    child={k:environment[k] for k in RUNTIME_KEYS if k in environment}
    require(all(child.get(k) for k in ('ACTIONS_RUNTIME_TOKEN','ACTIONS_RESULTS_URL','GITHUB_RUN_ID')))
    with tempfile.TemporaryDirectory(prefix='artifact-action-') as temporary:
        output=Path(temporary)/'outputs';output.touch(mode=0o600)
        child.update({'GITHUB_OUTPUT':str(output),'INPUT_NAME':name,'INPUT_PATH':str(stage/'*'),
                      'INPUT_IF-NO-FILES-FOUND':'error','INPUT_RETENTION-DAYS':'1','INPUT_COMPRESSION-LEVEL':'0',
                      'INPUT_OVERWRITE':'false','INPUT_INCLUDE-HIDDEN-FILES':'false'})
        process=subprocess.run(['node',str(Path(action_path).absolute())],env=child,cwd=stage,
                               stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=600)
        require(process.returncode == 0)
        raw=ssh_transfer.read(output,16384).decode();values={}
        lines=iter(raw.splitlines())
        for line in lines:
            if not line:continue
            if '<<' in line:
                key,delimiter=line.split('<<',1)
                require(re.fullmatch('[A-Za-z0-9_-]{1,128}',delimiter))
                value=next(lines,None);require(value is not None and next(lines,None) == delimiter)
            else:
                key,separator,value=line.partition('=');require(separator)
            require(key in ('artifact-id','artifact-digest','artifact-url') and key not in values)
            values[key]=value
        require(re.fullmatch('[1-9][0-9]*',values.get('artifact-id','')) and
                artifact_receive.HEX.fullmatch(values.get('artifact-digest','')))
        return {'id':int(values['artifact-id']),'digest':values['artifact-digest']}
