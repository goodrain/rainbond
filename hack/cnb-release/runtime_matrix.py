"""Fresh native cold/warm acceptance for generated Node/PNPM data."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

import runtime_generation as generation

HERE=Path(__file__).resolve().parent
DIGEST=re.compile('sha256:[a-f0-9]{64}\\Z')


def call(args):
 result=subprocess.run([str(x) for x in args],capture_output=True,text=True,timeout=900)
 if result.returncode:raise ValueError('generated runtime acceptance command failed: '+str(args[0]))
 return result.stdout.strip()


def matrix_inputs(lock,manifest,architecture,*,all_versions=False):
 if not lock.get('runtime_inputs'):return []
 rows=lock['runtime_inputs']['roles'].get('node-engine',{}).get(architecture,{}).get('sdk_inputs',[])
 defaults=[r['version'] for r in manifest['languages']['nodejs'] if r.get('default')]
 generation.require(len(defaults)==1 and any(r['version']==defaults[0] for r in rows),'native Node default is outside generated SDK inputs')
 if all_versions:
  versions={r['version'] for r in manifest['languages']['nodejs']}
  generation.require(versions <= {r['version'] for r in rows},'a selectable Node version is absent from native generated SDK inputs')
  return [(version,manager) for version in sorted(versions,key=lambda v:tuple(map(int,v.split('.')))) for manager in ('npm','pnpm')]
 old=json.loads((HERE/'runtime-vendor/node-port3/runtime-profile.json').read_text())['sdks'];versions={defaults[0]}
 for row in rows:
  known=old.get(architecture+'/'+row['version'])
  if known is None or 'sha256:'+known['archive_sha256']!=row['checksum']:versions.add(row['version'])
 return [(version,manager) for version in sorted(versions,key=lambda v:tuple(map(int,v.split('.')))) for manager in ('npm','pnpm')]


def profiles(lock,manifest,architecture,output,execute):
 output=Path(output);node_version=lock['runtime_inputs']['roles']['node-engine'][architecture]['version']
 pnpm_versions={r['version'] for r in manifest['buildpacks'] if r['id']=='goodrain/pnpm-install' and r['arch']==architecture}
 generation.require(len(pnpm_versions)==1,'native PNPM buildpack identity missing');pnpm_version=next(iter(pnpm_versions))
 generation.require(all(re.fullmatch('[A-Za-z0-9_.-]+',v) for v in (node_version,pnpm_version)),'unsafe profile coordinate')
 container=execute(['docker','create','--platform','linux/'+architecture,'--entrypoint','/not-executed',manifest['images']['builder']]).strip();generation.require(re.fullmatch('[a-f0-9]{12,64}',container),'static profile container identity malformed')
 result={}
 try:
  for kind,relative in [('node','paketo-buildpacks_node-engine/'+node_version+'/npm-security'),('pnpm','goodrain_pnpm-install/'+pnpm_version+'/pnpm-security')]:
   target=output/(kind+'-runtime-profile.json');execute(['docker','cp',container+':/cnb/buildpacks/'+relative+'/runtime-profile.json',str(target)])
   generation.require(target.is_file() and not target.is_symlink() and 0<target.stat().st_size<=8*1024**2,'bounded generated profile missing');json.loads(target.read_bytes());result[kind]=target
 finally:execute(['docker','rm','-f',container])
 return result


def accept(lock,manifest,architecture,scanner,output,execute=call,scan=None,*,all_versions=False):
 from smoke import scan_image
 scan=scan or scan_image;matrix=matrix_inputs(lock,manifest,architecture,all_versions=all_versions)
 if not matrix:return {'complete':True,'cases':[],'kind':'no-generated-runtime-inputs'}
 output=Path(output);output.mkdir(parents=True,exist_ok=False);profile_files=profiles(lock,manifest,architecture,output,execute);cases=[]
 script=HERE/'runtime_matrix_check.js';generation.require(script.is_file() and not script.is_symlink(),'fixed runtime verifier missing')
 for version,manager in matrix:
  generation.require(generation.VERSION.fullmatch(version),'runtime matrix version must be exact')
  image='cnb-runtime-'+manager+'-'+version+':'+architecture
  with tempfile.TemporaryDirectory(prefix='runtime-app-') as directory:
   root=Path(directory);package={'name':'cnb-smoke','version':'1.0.0','scripts':{'start':'pnpm exec node index.js' if manager=='pnpm' else 'node index.js'}};files={'package.json':json.dumps(package),'index.js':'console.log("cnb-smoke");'};environment={}
   if manager=='pnpm':files['pnpm-lock.yaml']="lockfileVersion: '9.0'\nsettings:\n  autoInstallPeers: true\n  excludeLinksFromLockfile: false\nimporters:\n  .: {}\n"
   for name,body in files.items():p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(body)
   environment={**environment,'BP_NODE_VERSION':version}
   for round in ('cold','warm'):
    command=['pack','build',image,'--path',root,'--builder',manifest['images']['builder'],'--run-image',manifest['images']['run'],'--platform','linux/'+architecture,'--env','BP_DEPENDENCY_MIRROR='+manifest['dependency_mirror']]
    for name,value in environment.items():command+=['--env',name+'='+value]
    if round=='cold':command.append('--clear-cache')
    log=execute(command);(output/(manager+'-'+version+'-'+round+'-build.log')).write_text(log)
    if round=='warm':generation.require(re.search(r'Reusing cached layer[^\n]*paketo-buildpacks_node-engine',log) is not None,'warm build did not verify/reuse the Node layer')
    inspected=json.loads(execute(['docker','image','inspect',image]));generation.require(len(inspected)==1 and inspected[0].get('Os')=='linux' and inspected[0].get('Architecture')==architecture and DIGEST.fullmatch(inspected[0].get('Id','')),'actual native runtime image identity missing');config=inspected[0]['Id']
    scan(scanner,config,architecture)
    run=['docker','run','--rm','--platform','linux/'+architecture,'--network','none','--cap-drop','ALL','--security-opt','no-new-privileges','--memory','512m','--pids-limit','64','-v',str(script)+':/tmp/runtime-matrix-check.js:ro']
    for kind,path in profile_files.items():run+=['-v',str(path)+':/tmp/runtime-'+kind+'.json:ro']
    raw=execute([*run,'--entrypoint','/cnb/lifecycle/launcher',config,'--','node','/tmp/runtime-matrix-check.js',version,architecture,manager]);value=json.loads(raw)
    generation.require(value.get('node')==version and value.get('npm')=='11.21.3' and value.get('inventory_verified') is True and (manager!='pnpm' or value.get('pnpm')==lock['pnpm']['version']),'scanned runtime CLI or physical inventory differs')
    cases.append({'version':version,'manager':manager,'round':round,'config_digest':config,'architecture':architecture,'runtime':value,'network':'none','strict_scan_before_runtime':True})
   execute(['docker','image','rm','-f',image])
 result={'schema_version':1,'kind':'generated-runtime-native-acceptance','complete':True,'builder':manifest['images']['builder'],'architecture':architecture,'profile_sha256':{k:generation.digest(p) for k,p in profile_files.items()},'verifier_sha256':generation.digest(script),'cases':cases}
 (output/'result.json').write_bytes(generation.canonical(result));return result
