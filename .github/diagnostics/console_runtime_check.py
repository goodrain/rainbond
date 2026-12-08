import hashlib,json,os,platform,sys,traceback
from pathlib import Path
sys.path.insert(0,'hack/release')
import console_native_export as exporter
import console_native_runtime as runtime
assert os.environ['GITHUB_REPOSITORY']=='goodrain/rainbond'and os.environ['GITHUB_REF']=='refs/heads/codex/console-runtime-a-20261208'
arch=os.environ['ARCHITECTURE'];assert platform.machine()=={'amd64':'x86_64','arm64':'aarch64'}[arch]
base=Path(os.environ['RUNNER_TEMP'])/'console-runtime-recheck';base.mkdir(mode=0o700);out=base/'evidence';out.mkdir()
paths=list(Path(os.environ['RUNNER_TEMP'],'original').rglob('sqlite-build.json'));assert len(paths)==1
raw=paths[0].read_bytes();capture=json.loads(raw);subject=capture['subject'];producer=capture['producer']
assert producer['run_id']==47972922421 and producer['attempt']==1 and producer['source_sha']=='fa123d60688e96c6d1c0327767baa8ed223c55ad'
assert subject['architecture']==arch and subject['source_commit']=='84d29e5e7204990681a2b40335cb20e66ebb0aac'
image=subject['image'];assert image.startswith('docker.io/rainbond/rainbond:dev-cnb-normal-preflight-47972922421.1@sha256:')
# Per-architecture original record uses the logical multi-arch version in subject.image.
# Read by immutable digest, independent of whether that logical tag was published.
image='docker.io/rainbond/rainbond@'+subject['native_digest']
exporter.command(['docker','pull','--platform','linux/'+arch,image],capture=False)
actual=json.loads(exporter.command(['docker','image','inspect',image]))[0]
assert actual['Id']==subject['config_digest']and actual['Architecture']==arch and actual['Os']=='linux'
old='python:3.11.18-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34'
exporter.command(['docker','pull',old],capture=False)
versions={}
for label,ref in [('old',old),('new',image)]:
 body=runtime.invoke(ref,'/usr/local/bin/python',['-c','import json,sqlite3;print(json.dumps({"version":sqlite3.sqlite_version}))'],[],exporter.command)
 versions[label]=json.loads(body)['version']
report={'diagnostic_only':True,'actual_original_run':47972922421,'actual_subject':subject,'source_capture_sha256':hashlib.sha256(raw).hexdigest(),'actual_versions':versions,'candidate_code_executed':'only fixed original synthetic SQLite normal-operation probes; no service/customer environment','normal_original_gate_authority':False}
try:
 report['legacy_WAL_result']=runtime.wal_check(image,old,base/'legacy-WAL',exporter.command,True)
 report['WAL_check_passed']=True
except Exception as error:
 frames=[];tb=error.__traceback__
 while tb:
  module=tb.tb_frame.f_globals.get('__name__','');fn=tb.tb_frame.f_code.co_name
  if module in {'console_native_runtime','console_native_export','platform_scan_evidence'}:frames.append({'module':module,'function':fn,'line':tb.tb_lineno})
  tb=tb.tb_next
 report.update(WAL_check_passed=False,error_type=type(error).__name__,source_frames=frames)
 # Fixed validation messages only, never raw subprocess stderr or candidate output.
 allowed={'legacy WAL protocol timed out','actual old SQLite WAL was not produced','actual SQLite/session/old-WAL roundtrip failed'}
 if str(error)in allowed:report['guard']=str(error)
finally:
 (out/'runtime-result.json').write_text(json.dumps(report,sort_keys=True,indent=2)+'\n')
 print(json.dumps(report,sort_keys=True))
assert report['WAL_check_passed'],'original WAL check failed; exact safe phase retained'
