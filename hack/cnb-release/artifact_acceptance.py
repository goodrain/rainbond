#!/usr/bin/env python3
"""Narrow <10 MiB remote acceptance. Never builds packages, touches TOS, or cleans CAS.

Run only by the designated workflow owner. The production path uses relay.py's
already-live reservation; this probe owns the SAME COMMON lease for its lifetime.
"""
import argparse
from contextlib import contextmanager
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import artifact_handoff as handoff
import artifact_receive
import artifact_upload
import namespace
import ssh_chunks
import ssh_transfer

LEASE_MODULES = ('namespace','inventory','server_archive','ssh_receiver','artifact_receive')


def serve_lease(value, source, target, *, home=None):
    import server_archive
    require = artifact_receive.require
    require(type(value) is dict and set(value) == {'context','files','manifest_sha256'})
    namespace.context(value['context'])
    require(artifact_receive.HEX.fullmatch(value['manifest_sha256']) and type(value['files']) is dict
            and 0 < len(value['files']) <= 16 and sum(value['files'].values()) <= 10*1024**2
            and all(artifact_receive.HEX.fullmatch(k) and type(v) is int and 0 < v <= 2*1024**2 for k,v in value['files'].items()))
    root,cache,task = namespace.paths(value['context'],home)
    token = artifact_receive.sha(value)
    marker = dict(schema_version=1,reservation_id=token,owner_pid=os.getpid(),context=value['context'],
                  files=value['files'],manifest_sha256=value['manifest_sha256'],incoming_bytes=sum(value['files'].values()),reserve_bytes=1024**3)
    with server_archive.pack_lock(root,timeout_seconds=0):
        namespace.reserve_marker(root,marker)
        try:
            free=artifact_receive.shutil.disk_usage(root).free;needed=sum(value['files'].values())+1024**3
            target.write(namespace.canonical(dict(reservation_id=token,files=value['files'],available_bytes=free,
                         required_transfer_live_bytes=needed,required_package_live_bytes=needed))+b'\n');target.flush()
            require(source.readline(1025) == b'{"operation":"quit"}\n')
            target.write(b'{"closed":true}\n');target.flush()
        finally:
            path=namespace.regular(root/'.cnb-transfer-reservation.json',2*1024**2)
            require(json.loads(path.read_bytes()) == marker)
            path.unlink()


@contextmanager
def lease(environment, initial, source_root, pins):
    names=(*LEASE_MODULES,'artifact_acceptance')
    sources={}
    for name in names:
        raw=ssh_transfer.read(Path(source_root)/(name+'.py'),128*1024)
        artifact_receive.require(hashlib.sha256(raw).hexdigest() == pins[name+'.py'])
        sources[name]=raw.decode('utf-8')
    # Acceptance imports caller modules, so load public dependencies before it.
    for name in ('ssh_auth','ssh_chunks','phase_log','ssh_transfer','artifact_handoff','artifact_upload'):
        raw=ssh_transfer.read(Path(source_root)/(name+'.py'),128*1024)
        artifact_receive.require(hashlib.sha256(raw).hexdigest() == pins[name+'.py'])
        sources[name]=raw.decode('utf-8')
    order=(*LEASE_MODULES,'ssh_auth','ssh_chunks','phase_log','ssh_transfer','artifact_handoff','artifact_upload','artifact_acceptance')
    kit=base64.b64encode(gzip.compress(namespace.canonical(sources),mtime=0)).decode()
    code='KIT='+repr(kit)+'\nPINS='+repr(pins)+'\nORDER='+repr(order)+'''\nimport base64,gzip,hashlib,json,sys,types
try:
 SOURCES=json.loads(gzip.decompress(base64.b64decode(KIT,validate=True)))
 for name in ORDER:
  raw=SOURCES[name].encode('utf-8')
  if hashlib.sha256(raw).hexdigest()!=PINS[name+'.py']:raise ValueError('source')
  module=types.ModuleType(name);module.__file__='<pinned-public-source>';sys.modules[name]=module
  exec(compile(raw,module.__file__,'exec'),module.__dict__)
 raw=sys.stdin.buffer.readline(16385)
 if len(raw)>16384 or not raw.endswith(b'\\n'):raise ValueError('request')
 sys.modules['artifact_acceptance'].serve_lease(json.loads(raw),sys.stdin.buffer,sys.stdout.buffer)
except BaseException:
 sys.stdout.write('{"stage":"acceptance_lease_failed","exit_code":2}\\n');sys.stdout.flush();raise SystemExit(2)from None
'''
    artifact_receive.require(len(code.encode()) <= 65536,'source')
    with ssh_transfer.connection(environment) as (credentials,endpoint,known,child):
        process=subprocess.Popen(ssh_transfer.command(credentials,endpoint,known,code),stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=child,start_new_session=True,bufsize=0)
        try:
            channel=ssh_chunks.Channel(process,max_frame=16384)
            budget=channel.request(initial,timeout=30)
            artifact_receive.require(budget.get('files') == initial['files'] and artifact_receive.HEX.fullmatch(budget.get('reservation_id','')))
            yield budget
            artifact_receive.require(channel.request({'operation':'quit'},timeout=10) == {'closed':True})
            process.stdin.close();artifact_receive.require(process.wait(timeout=10) == 0)
        finally:
            if process.poll() is None:ssh_transfer.stop(process)
            if not process.stdin.closed:process.stdin.close()
            if not process.stdout.closed:process.stdout.close()


def run(work, action, pins, environment):
    work=namespace.unlinked(work);artifact_receive.require(not work.exists());work.mkdir(mode=0o700)
    data=namespace.directory(work/'data',work);receipts=namespace.directory(work/'receipts',work)
    context=namespace.context(dict(release='v0.0.0-release',snapshot='0'*16,run_id=environment['GITHUB_RUN_ID'],
                                  attempt=int(environment['GITHUB_RUN_ATTEMPT']),source=environment['GITHUB_SHA']))
    rows=[]
    for i in range(7):
        body=hashlib.sha256(namespace.canonical(dict(context=context,index=i))).digest()*(32768+i)
        name='probe-'+str(i);(data/name).write_bytes(body)
        rows.append(dict(path=name,sha256=hashlib.sha256(body).hexdigest(),size=len(body)))
    plan=work/'plan.json';plan.write_bytes(namespace.canonical(dict(schema_version=1,files=rows))+b'\n')
    plan_sha=namespace.sha(plan)
    initial=dict(context=context,manifest_sha256=plan_sha,files={r['sha256']:r['size'] for r in rows})
    source_root=Path(__file__).resolve().parent
    with lease(environment,initial,source_root,pins) as budget:
        result=handoff.transfer(plan,plan_sha,data,environment,context=context,manifest_sha256=plan_sha,provenance_sha256=plan_sha,
            reservation=budget['reservation_id'],budget=budget,source_root=source_root,
            pins={n+'.py':pins[n+'.py'] for n in handoff.MODULES},work_root=work,receipt_dir=receipts,summary=environment.get('GITHUB_STEP_SUMMARY'),
            upload=lambda name,stage:artifact_upload.action_upload(name,stage,environment,action))
    result.update(test_only=True,remote_producer=dict(run_id=context['run_id'],attempt=context['attempt'],source=context['source']))
    handoff.emit_receipt(work/'result.json',result,environment.get('GITHUB_STEP_SUMMARY'))
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work-dir',required=True);parser.add_argument('--upload-action',required=True)
    parser.add_argument('--fingerprint',required=True);parser.add_argument('--fingerprint-sha256',required=True)
    args=parser.parse_args()
    try:
        raw=ssh_transfer.read(args.fingerprint,16384)
        artifact_receive.require(hashlib.sha256(raw).hexdigest() == args.fingerprint_sha256)
        pins=json.loads(raw)
        for name,digest in pins.items():
            artifact_receive.require('/' not in name and namespace.sha(Path(__file__).resolve().parent/name) == digest)
        run(Path(args.work_dir),args.upload_action,pins,dict(os.environ))
        print('{"stage":"artifact_acceptance_complete","verified":true}')
        return 0
    except artifact_receive.Failure as error:
        print(json.dumps(error.record(),sort_keys=True));return 2
    except BaseException:
        print('{"stage":"artifact_acceptance_failed","exit_code":2}')
        return 2


if __name__ == '__main__':raise SystemExit(main())
