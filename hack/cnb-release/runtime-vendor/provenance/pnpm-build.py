import base64,gzip,hashlib,importlib.util,json,os,pathlib,shutil,tarfile
R=pathlib.Path.cwd();OUT=R/'work/pnpm-vendor-port2';tree=OUT/'tree';official=OUT/'official';official.mkdir(exist_ok=True)
spec=importlib.util.spec_from_file_location('verified_npm_builder','/private/tmp/cnb-parallel-handoff-20261205/npm-vendor-port3/build.py');build=importlib.util.module_from_spec(spec);spec.loader.exec_module(build)
inputs=[('pnpm',R/'work/pnpm-official-candidates/pnpm-10.34.9.tgz','7e8a946108e7baab119e51d27c24d6178b46545422643dbc91e34e2f1ee32e0f'),('tar',R/'outputs/node-sdk-audit/official-packages/tar-8.1.3/original.tgz','a2033bf728af32611dc8d82987d4fd151226bc018f0d401a167cd90b7f50972c'),('cross-spawn',R/'work/pnpm-official-candidates/cross-spawn-7.1.1.tgz','362828f7bf26b4140738209c146c9ba65aa9e1ffa9005a289ac9e24b26fc7c05')]
for name,source,expected in inputs:
 assert build.digest(source)==expected
 destination=official/name
 if not destination.exists():build.extract(source,destination)
if tree.exists():shutil.rmtree(tree)
shutil.copytree(official/'pnpm/package',tree,symlinks=True);before=build.inventory(tree)
for name in ['tar','cross-spawn']:
 target=tree/'dist/node_modules'/name;shutil.rmtree(target);shutil.copytree(official/name/'package',target,symlinks=True)
path=tree/'dist/node_modules/node-gyp/lib/install.js';s=path.read_text();old=s
start=s.index('            await pipeline(\n');end=s.index('\n          } catch (err)',start)
reviewed=(R/'work/port3-pnpm-inspection/reviewed-node-gyp12.4-install.js').read_text();a=reviewed.index('            const checksumStream = new ShaSum(');b=reviewed.index('\n          } catch (err)',a);s=s[:start]+reviewed[a:b]+s[end:];path.write_text(s)
p=tree/'dist/node_modules/node-gyp/package.json';d=json.loads(p.read_bytes());assert d['version']=='11.5.0'and d['dependencies']['tar']=='^7.4.3';d['dependencies']['tar']='8.1.3';d['engines']['node']='>=22.9.0';d['rainbondVendor']={'identity':'rainbond-pnpm-10.34.9-tar8.1.3-port.2','source':'node-gyp11.5.0 plus exact tar8 input/checksum stream adapter already reviewed in npm port3'};p.write_text(json.dumps(d,indent=2)+'\n')
p=tree/'package.json';d=json.loads(p.read_bytes());assert d['version']=='10.34.9';d['engines']['node']='>=22.9.0';d['os']=['linux'];d['rainbondVendor']={'identity':'rainbond-pnpm-10.34.9-tar8.1.3-port.2','scope':'Linux amd64/arm64 only; PNPM CLI bundle unchanged; explicit node-gyp tar API port and physical cross-spawn7.1.1'};p.write_text(json.dumps(d,indent=2)+'\n')
identity={'schema_version':1,'identity':'rainbond-pnpm-10.34.9-tar8.1.3-port.2','upstream_distribution':False,'upstream_pnpm':'10.34.9','node_gyp':'11.5.0 with reviewed stream adapter','tar':'8.1.3','cross_spawn':'7.1.1','platform_scope':['linux'],'target_node':'>=22.9.0','inputs':{name:{'sha256':expected,'bytes':source.stat().st_size}for name,source,expected in inputs},'security_approved':False,'published':False};(tree/'rainbond-vendor.json').write_bytes(build.canonical(identity))
for p in[tree,*tree.rglob('*')]:
 if p.is_dir()and not p.is_symlink():p.chmod(0o755)
after=build.inventory(tree);(OUT/'files.json').write_bytes(build.canonical(after));original={r['path']:r for r in before};current={r['path']:r for r in after};changed=[name for name in sorted(set(original)|set(current))if original.get(name)!=current.get(name)]
assert all(name.startswith(('dist/node_modules/tar/','dist/node_modules/cross-spawn/'))or name in ['package.json','rainbond-vendor.json','dist/node_modules/node-gyp/package.json','dist/node_modules/node-gyp/lib/install.js']for name in changed)
assert (tree/'dist/pnpm.cjs').read_bytes()==(official/'pnpm/package/dist/pnpm.cjs').read_bytes()
archive=OUT/'rainbond-pnpm-10.34.9-tar8.1.3-port.2.tgz'
with archive.open('wb')as output,gzip.GzipFile(fileobj=output,filename='',mtime=0,mode='wb',compresslevel=9)as compressed,tarfile.open(fileobj=compressed,mode='w',format=tarfile.PAX_FORMAT)as package:
 for path in[tree,*sorted(tree.rglob('*'))]:
  name='package'+(''if path==tree else'/'+path.relative_to(tree).as_posix());entry=tarfile.TarInfo(name);entry.uid=entry.gid=0;entry.uname=entry.gname='';entry.mtime=0
  if path.is_symlink():entry.type=tarfile.SYMTYPE;entry.linkname=os.readlink(path);entry.mode=0o777;package.addfile(entry)
  elif path.is_dir():entry.type=tarfile.DIRTYPE;entry.mode=0o755;package.addfile(entry)
  else:
   entry.mode=path.stat().st_mode&0o777;entry.size=path.stat().st_size
   with path.open('rb')as stream:package.addfile(entry,stream)
result={**identity,'archive_sha256':build.digest(archive),'archive_bytes':archive.stat().st_size,'inventory_sha256':build.digest(OUT/'files.json'),'inventory_files':len(after),'changed_files':changed,'PNPM_core_bundle_unchanged':True,'runtime_executed':False,'strict_scan_executed':False,'ready':False};(OUT/'RESULT.json').write_text(json.dumps(result,indent=2)+'\n');print(json.dumps({k:v for k,v in result.items()if k!='changed_files'},indent=2))
