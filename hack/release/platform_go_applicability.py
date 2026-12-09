"""Reviewed package/platform scopes; compute per-binary evidence, never a VEX ignore."""
import json
import os
from pathlib import Path
import re
import shlex

import platform_scan_evidence as e
import platform_scan_tools as tools_api
import platform_local_go_sources as local_sources

RULES={
    'CVE-2026-41567':{'module':'github.com/docker/docker','versions':['23.0.15+incompatible','25.0.6+incompatible'],
        'packages':['github.com/docker/docker/daemon','github.com/docker/docker/api/server'],
        'url':'https://github.com/moby/moby/security/advisories/GHSA-x86f-5xw2-fm2r'},
    'CVE-2026-42306':{'module':'github.com/docker/docker','versions':['23.0.15+incompatible','25.0.6+incompatible'],
        'packages':['github.com/docker/docker/daemon','github.com/docker/docker/api/server'],
        'url':'https://github.com/moby/moby/security/advisories/GHSA-rg2x-37c3-w2rh'},
    'CVE-2026-55108':{'module':'github.com/oam-dev/kubevela','versions':['1.1.0-alpha.4.0.20210625105426-e176fcfc56f0'],
        'packages':['github.com/oam-dev/kubevela/pkg/controller/utils'],
        'url':'https://github.com/kubevela/kubevela/security/advisories/GHSA-fmgp-q6jx-gg3x'},
}
PLATFORM_RULES={
    'CVE-2025-15558':{'module':'github.com/docker/cli','versions':['25.0.1+incompatible'],
        'packages':['github.com/docker/cli/cli-plugins/manager'],'condition':'windows_only',
        'affected_goos':['windows'],'url':'https://github.com/docker/cli/security/advisories/GHSA-p436-gjf2-799p',
        'go_advisory':'https://pkg.go.dev/vuln/GO-2026-4610'},
}
ALL_RULES={**RULES,**PLATFORM_RULES}
COMPONENTS={'rbd-api':'api','rbd-chaos':'chaos','rbd-worker':'worker','rbd-mq':'mq','rbd-init-probe':'init-probe','rainbond-operator':'operator'}
SETTINGS={'GOOS','GOARCH','CGO_ENABLED','GOAMD64','GOARM64','GOARM','GOMIPS','GOMIPS64','GOPPC64','GORISCV64','GOEXPERIMENT',
    'CGO_CFLAGS','CGO_CPPFLAGS','CGO_CXXFLAGS','CGO_LDFLAGS'}
SUM=re.compile(r'h1:[A-Za-z0-9+/]{43}=\Z')


def binding(subject,binary):
    value={**{k:subject[k]for k in('role','architecture','image','native_digest','config_digest','source_commit')},
        **{k:binary[k]for k in('path','original_sha256','unpacked_sha256')},'buildinfo_sha256':binary['buildinfo']['raw_buildinfo_sha256']}
    if'physical_binary'in binary:value['physical_binary']=dict(binary['physical_binary'])
    return value


def options(info):
    settings=info['settings'];e.require(settings.get('GOOS')=='linux'and settings.get('CGO_ENABLED')in('0','1'),'exact native Go build settings missing')
    allowed=SETTINGS|{'vcs','vcs.revision','vcs.time','vcs.modified','DefaultGODEBUG','-tags','-compiler','-buildmode','-trimpath','-ldflags','-gcflags','-asmflags','-race','-msan','-asan','-pgo'}
    e.require(set(settings)<=allowed and settings.get('-compiler','gc')=='gc'and settings.get('-buildmode','exe')in('exe','pie'),'unreviewed Go compilation mode/settings')
    values={k:v for k,v in settings.items()if k in SETTINGS}
    e.require(all(isinstance(v,str)and not any(c in v for c in('\n','\r','\x00'))for v in settings.values()),'unsafe Go setting')
    tags=sorted(filter(None,re.split(r'[,\s]+',' '.join(shlex.split(settings.get('-tags',''))))))
    flags=['-tags='+','.join(tags)]if tags else[]
    for key in('-race','-msan','-asan'):
        if key in settings:e.require(settings[key]=='true','unreviewed Go instrumentation');flags.append(key)
    return {'environment':values,'tags':tags,'flags':flags}


def recipe_build(body,info):
    text=body.decode().replace('\\\n',' ');commands=re.findall(r'\bgo build\s+([^\n]+)',text)
    e.require(not re.search(r'\bGOFLAGS(?:\s|=)|-(?:overlay|modfile|toolexec)\b',text)
        and all(value=='off'for value in re.findall(r'\bGOWORK[= ]+([^\s]+)',text)),'unreviewed source overlay or ambient build flags')
    e.require(len(commands)==1,'one reviewed Docker Go build command required')
    tokens=shlex.split(commands[0].strip().rstrip(';'));tags=[];targets=[];instrumentation=[];mode='exe';i=0
    valued={'-tags','-o','-ldflags','-gcflags','-asmflags','-buildmode','-compiler'}
    while i<len(tokens):
        token=tokens[i];key,sep,value=token.partition('=')
        if key in valued:
            if not sep:i+=1;e.require(i<len(tokens),'incomplete Docker Go build flag');value=tokens[i]
            if key=='-tags':tags=sorted(filter(None,re.split(r'[,\s]+',value)))
            if key=='-buildmode':mode=value
        elif token.startswith('-'):e.require(token in('-a','-trimpath','-v','-race','-msan','-asan'),'unreviewed Docker Go build flag')
        else:targets.append(token)
        if token in('-race','-msan','-asan'):instrumentation.append(token)
        i+=1
    e.require(len(targets)==1 and re.fullmatch(r'(?:\./[A-Za-z0-9_/-]+|[A-Za-z0-9_-]+\.go)',targets[0]),'one source entrypoint required')
    actual=options(info);e.require(tags==actual['tags']and sorted(instrumentation)==sorted(f for f in actual['flags']if f in('-race','-msan','-asan'))
        and mode==info['settings'].get('-buildmode','exe'),'binary build tags/instrumentation differ from source recipe')
    cgo=re.findall(r'CGO_ENABLED[= ]+([01])\b',text)
    e.require(cgo and actual['environment']['CGO_ENABLED']==cgo[-1],'binary CGO differs from source recipe')
    return {'entrypoint':targets[0],'options':actual}


def inventory(raw,entrypoint,source_root=None):
    decoder=json.JSONDecoder();text=raw.decode();rows=[]
    while text.strip():
        value,end=decoder.raw_decode(text.lstrip());text=text.lstrip()[end:]
        e.require(not value.get('Error')and not value.get('Incomplete')and len(rows)<20000,'incomplete compilation package inventory')
        row={'path':value['ImportPath'],'name':value.get('Name'),'imports':[value.get('ImportMap',{}).get(p,p)for p in value.get('Imports',[])]}
        if value.get('Module'):
            module=value['Module'];effective=module.get('Replace')or module
            row['module']={'path':module['Path'],'effective_path':effective['Path'],'version':effective.get('Version','').removeprefix('v'),
                'sum':effective.get('Sum',''),'main':module.get('Main',False)}
            if effective['Path'].startswith(('./','../','/')):
                e.require(source_root is not None and value.get('Dir'),'local package source directory missing')
                root=Path(source_root).resolve();directory=Path(value['Dir'])
                e.require(directory.is_relative_to(root)and directory.resolve()==directory,'local package source directory escapes checkout')
                row['module']['requested_version']=module.get('Version','').removeprefix('v')
                row['source_directory']=str(directory.relative_to(root))
                row['source_files']=sorted({str(directory.relative_to(root)/name)for field in local_sources.SOURCE_FIELDS for name in value.get(field,[])})
        rows.append(row)
    paths={r['path']for r in rows};e.require(len(rows)==len(paths)>0,'duplicate/empty compilation package inventory')
    e.require(sum(r['path']==entrypoint and r['name']=='main'for r in rows)==1,'actual binary entrypoint missing from package inventory')
    e.require(all(p in paths or p=='C'for r in rows for p in r['imports']),'package inventory dependency closure incomplete')
    return sorted(rows,key=lambda x:x['path'])


def native_part(proof,subject,read):
    ref=proof['native_parts'][subject['role']+'/'+subject['architecture']];raw=read(ref)
    e.require(e.sha(raw)==ref['sha256']and len(raw)==ref['size'],'original native part differs')
    part=json.loads(raw);component=COMPONENTS[subject['role']];repo='goodrain/rainbond-operator'if component=='operator'else'goodrain/rainbond'
    e.require(part.get('kind')=='rainbond-platform-native-part'and part.get('producer')==proof['producer']and part.get('role')==subject['role']
        and part.get('architecture')==subject['architecture']and part.get('checkout')=={'kind':'git','repository':'https://github.com/'+repo,'commit':subject['source_commit']}
        and part.get('original_dockerfile_sha256')==part.get('actual_dockerfile_sha256')and e.SHA256.fullmatch(part.get('actual_dockerfile_sha256','')),
        'same-producer source/recipe binding missing')
    return part


def collect(subject,binary,part,work,tools,env):
    """Only trusted git/Go introspection runs; no source builds or candidate execution."""
    info=binary['buildinfo'];component=COMPONENTS[subject['role']];owner='rainbond-operator'if component=='operator'else'rainbond'
    e.require(re.fullmatch('[a-f0-9]{40}',subject['source_commit'])and info['settings'].get('GOARCH')==subject['architecture'],'source or architecture missing')
    e.require(info['settings'].get('vcs.modified','false')=='false'and info['settings'].get('vcs.revision',subject['source_commit'])==subject['source_commit'],'binary source revision differs')
    where=Path(work)/('compile-'+owner+'-'+subject['source_commit']);where.mkdir(mode=0o700,parents=True,exist_ok=True)
    public_env={k:v for k,v in env.items()if k in{'PATH','HOME','LANG','LC_ALL','GOCACHE','SSL_CERT_FILE','SSL_CERT_DIR','HTTPS_PROXY','HTTP_PROXY','https_proxy','http_proxy','NO_PROXY','no_proxy'}}
    child={**public_env,'GIT_CONFIG_GLOBAL':os.devnull,'GIT_CONFIG_NOSYSTEM':'1','GIT_TERMINAL_PROMPT':'0','GOTOOLCHAIN':'local','GOENV':'off','GOWORK':'off','GOFLAGS':'',
        'GOSUMDB':'sum.golang.org','GOPROXY':'https://proxy.golang.org','GONOSUMDB':'','GONOPROXY':'','GOPRIVATE':'','GOMODCACHE':str(where/'module-cache')}
    source=where/'source'
    def git(*args):return tools_api.command(['git','-c','core.hooksPath='+os.devnull,'-C',source,*args],child).stdout.strip().decode()
    if not source.exists():
        source.mkdir();git('init','-q');git('fetch','--depth=1','https://github.com/goodrain/'+owner+'.git',subject['source_commit']);git('checkout','--detach','FETCH_HEAD')
    e.require(git('rev-parse','HEAD')==subject['source_commit']and not git('status','--porcelain'),'actual source checkout differs')
    recipe='Dockerfile'if component=='operator'else'hack/contrib/docker/'+component+'/Dockerfile';body=(source/recipe).read_bytes()
    e.require(e.sha(body)==part['actual_dockerfile_sha256'],'actual source Docker recipe differs from native producer')
    build=recipe_build(body,info);child.update(build['options']['environment'])
    e.require(tools_api.command([tools['go'],'version'],child).stdout.decode().startswith('go version go'+info['version']+' '),'inventory GoVersion differs from actual binary')
    official={};outside=where/'official';outside.mkdir(exist_ok=True)
    candidates={r['module']for r in ALL_RULES.values()}
    for module in info['packages']:
        if module['name']not in candidates:continue
        effective=e.effective_go_module(module)
        e.require(effective['path']==module['name']and effective['version']not in('','(devel)'),'affected module uses an unreviewed fork/local replacement')
        e.require(SUM.fullmatch(module.get('sum','')),'actual Go module checksum missing')
        # Outside the source module: its go.sum cannot bypass the public checksum DB.
        data=json.loads(tools_api.command([tools['go'],'-C',outside,'mod','download','-json',module['name']+'@v'+module['version']],child).stdout)
        e.require(not data.get('Error')and data.get('Path')==module['name']and data.get('Version')=='v'+module['version']and data.get('Sum')==module['sum']and SUM.fullmatch(data.get('GoModSum','')),
            'official public module checksum differs from actual binary')
        official[module['name']]={'version':module['version'],'sum':data['Sum'],'go_mod_sum':data['GoModSum'],'checksum_database':'sum.golang.org'}
    fields='ImportPath,Name,Imports,ImportMap,Module,Error,Incomplete,Dir,'+','.join(local_sources.SOURCE_FIELDS)
    command=[tools['go'],'-C',source,'list','-mod=readonly','-deps','-json='+fields,*build['options']['flags'],build['entrypoint']]
    raw=tools_api.command(command,child).stdout;rows=inventory(raw,info['path'],source)
    tools_api.command([tools['go'],'-C',source,'mod','verify'],child)
    e.require(not git('status','--porcelain'),'package listing modified producer source')
    result={'schema_version':1,'kind':'rainbond-go-compile-package-inventory','binding':binding(subject,binary),'source_repository':'goodrain/'+owner,
        'source_tree':git('rev-parse','HEAD^{tree}'),'native_part_sha256':e.sha(e.canonical(part)),
        'recipe_sha256':e.sha(body),'go_mod_sha256':e.file_sha(source/'go.mod'),'go_sum_sha256':e.file_sha(source/'go.sum'),
        'go_version':info['version'],'build':build,'exit_code':0,'packages':rows,'packages_sha256':e.sha(e.canonical(rows)),
        'package_count':len(rows),'go_list_stdout_sha256':e.sha(raw),'official_modules':official,'candidate_code_executed':False}
    if e.local_go_modules(info):
        archive=local_sources.capture(source,subject['source_commit'],result['source_tree'],where,tools_api.command,child)
        result['source_archive']=archive;result['local_sources']=local_sources.collect(source,info,rows,archive)
        e.require(not git('status','--porcelain'),'source changed during local module coverage collection')
    verify(result,subject,binary,part);return result


def verify(receipt,subject,binary,part):
    e.exportable(receipt);info=binary['buildinfo'];rows=receipt.get('packages',[])
    owner='rainbond-operator'if subject['role']=='rainbond-operator'else'rainbond'
    e.require(receipt.get('source_repository')=='goodrain/'+owner and part.get('role')==subject['role']and part.get('architecture')==subject['architecture']
        and part.get('checkout')=={'kind':'git','repository':'https://github.com/goodrain/'+owner,'commit':subject['source_commit']}
        and info['settings'].get('vcs.modified','false')=='false'and info['settings'].get('vcs.revision',subject['source_commit'])==subject['source_commit'],
        'source or native compilation receipt differs')
    e.require(receipt.get('schema_version')==1 and receipt.get('kind')=='rainbond-go-compile-package-inventory'and receipt.get('binding')==binding(subject,binary)
        and receipt.get('go_version')==info['version']and receipt.get('exit_code')==0 and receipt.get('candidate_code_executed')is False
        and receipt.get('package_count')==len(rows)>0 and receipt.get('packages_sha256')==e.sha(e.canonical(rows))
        and receipt.get('build',{}).get('options')==options(info)and info['settings']['GOARCH']==subject['architecture']
        and receipt.get('recipe_sha256')==part['actual_dockerfile_sha256']and part['actual_dockerfile_sha256']==part['original_dockerfile_sha256']
        and receipt.get('native_part_sha256')==e.sha(e.canonical(part)),'compile evidence source/recipe/flags/subject binding differs')
    e.require(all(e.SHA256.fullmatch(receipt.get(k,''))for k in('go_mod_sha256','go_sum_sha256','go_list_stdout_sha256'))and re.fullmatch('[a-f0-9]{40}',receipt.get('source_tree','')),'compile evidence inventories missing')
    paths={r['path']for r in rows};e.require(len(paths)==len(rows)and sum(r['path']==info['path']and r['name']=='main'for r in rows)==1
        and all(p in paths or p=='C'and info['settings']['CGO_ENABLED']=='1'for r in rows for p in r['imports']),'compile inventory incomplete or duplicated')
    for name,official in receipt['official_modules'].items():
        matches=[m for m in info['packages']if m['name']==name];used=[r['module']for r in rows if r.get('module',{}).get('path')==name]
        e.require(len(matches)==1 and used and official.get('version')==matches[0]['version']and official.get('sum')==matches[0].get('sum')and SUM.fullmatch(official.get('sum',''))
            and SUM.fullmatch(official.get('go_mod_sum',''))and official.get('checksum_database')=='sum.golang.org'
            and all(m['effective_path']==name and m['version']==official['version']and m.get('sum')==official['sum']for m in used),
            'affected module is absent, forked or lacks an official checksum binding')
        e.require(e.effective_go_module(matches[0])['path']==name,'affected module uses an unknown fork')
    local_sources.verify(info,receipt)
    return True


def decisions(raw,subject,binaries,receipts,part,*,derivative=None,raw_sha256=None,root_prefix=None):
    """Return remaining problems and narrow assessments; never edit raw findings."""
    remaining=e.problems(raw);assessments=[]
    for target in raw.get('Results',[]):
        if target.get('Type')!='gobinary'or target.get('Class')!='lang-pkgs':continue
        name=target.get('Target','')
        if root_prefix and name.startswith(root_prefix):name=name[len(root_prefix):]
        matches=[g for g in binaries if name.lstrip('/')==g['path']]if derivative is None else[derivative]
        if len(matches)!=1:continue
        binary=matches[0];receipt=receipts.get(binary['path'])
        if receipt is None:continue
        verify(receipt,subject,binary,part)
        for finding in target.get('Vulnerabilities')or[]:
            advisory=finding.get('VulnerabilityID');rule=ALL_RULES.get(advisory)
            if not rule or finding.get('PkgName')!=rule['module']or finding.get('Severity')not in('HIGH','CRITICAL'):continue
            version=str(finding.get('InstalledVersion','')).removeprefix('v');official=receipt['official_modules'].get(rule['module'])
            if version not in rule['versions']or not official or official['version']!=version:continue
            platform=None
            if advisory in PLATFORM_RULES:
                platform=e.linux_elf_platform(binary.get('physical_binary'),binary['buildinfo'],subject['architecture'],binary['unpacked_sha256'])
                if platform is None:continue
            else:
                paths=[row['path']for row in receipt['packages']]
                if any(path==prefix or path.startswith(prefix+'/')for prefix in rule['packages']for path in paths):continue
            problem={'target':target.get('Target'),'package':finding.get('PkgName'),'version':finding.get('InstalledVersion'),'advisory':advisory,'severity':finding.get('Severity')}
            if problem not in remaining:continue
            remaining.remove(problem);assessment={'advisory':advisory,'status':'not_affected','justification':'vulnerable_code_not_present',
                'official_advisory':rule['url'],'affected_packages':rule['packages'],'binding':binding(subject,binary),
                'module':rule['module'],'version':version,'module_sum':official['sum'],'compile_inventory_sha256':e.sha(e.canonical(receipt)),
                'raw_report_sha256':raw_sha256 or e.sha(e.canonical(raw))}
            if platform is not None:assessment.update(condition=rule['condition'],affected_goos=rule['affected_goos'],observed_platform=platform,go_advisory=rule['go_advisory'])
            assessments.append(assessment)
    return remaining,assessments
