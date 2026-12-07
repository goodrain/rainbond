import {spawnSync} from 'node:child_process';
const rules=[['connection_refused',/connection refused|ECONNREFUSED/i],['connection_timeout',/timed? out|timeout|deadline exceeded/i],
  ['network_unreachable',/network is unreachable|no route to host|EHOSTUNREACH/i],['DNS_failure',/no such host|could not resolve|ENOTFOUND/i],
  ['git_ref_missing',/reference not found|remote ref|couldn't find.*ref|not our ref/i],['HTTP_403',/403|forbidden/i],
  ['HTTP_404',/404|not found/i],['Git_checkout_failure',/checkout|revision|unknown revision/i],
  ['Git_clone_failure',/git|clone|repository|仓库/i],['region_API_failure',/api invoke error|region api/i],
  ['language_detection_failure',/language|语言|未识别/i],['parse_failure',/parse|解析/i],
  ['parameter_validation',/parameter|invalid|参数|字段/i]];
export function reasonCategory(value){return rules.find(([,r])=>r.test(String(value??'')))?.[0]??'unclassified';}
export function checkSummary(bean){
  const statuses=new Set(['checking','success','failure']);
  const present=bean!==null&&typeof bean==='object'&&Object.hasOwn(bean,'check_status');
  const known=statuses.has(bean?.check_status);
  return {check_status:statuses.has(bean?.check_status)?bean.check_status:'unknown',
    check_status_present:present,
    check_status_type:typeof bean?.check_status,
    check_status_known_enum:known?bean.check_status:null,
    check_status_unknown_label:known?null:!present||bean.check_status===undefined?'missing':bean.check_status===null?'null':bean.check_status===''?'empty':'unrecognized',
    service_count:Array.isArray(bean?.service_info)?bean.service_info.length:0,
    errors:(Array.isArray(bean?.error_infos)?bean.error_infos:[]).slice(0,12).map(row=>({
      reason:reasonCategory([row?.error_type,row?.error_info,row?.solve_advice].join(' ')),
      field_keys:Object.keys(row??{}).filter(k=>['error_type','error_info','solve_advice','code','status','error_code'].includes(k)),
      ...(Number.isInteger(row?.code)?{code:row.code}:{})}))};
}
export function observeCheckGet(api,onSummary){
  const original=api.get.bind(api);
  api.get=async(endpoint,...args)=>{
    const value=await original(endpoint,...args);
    if(/^\/console\/teams\/[^/]+\/apps\/[^/]+\/check$/.test(endpoint))
      onSummary({...checkSummary(value?.bean),response_has_bean:value!==null&&typeof value==='object'&&Object.hasOwn(value,'bean'),
        response_reason:reasonCategory(value?.msg_show??value?.msg)});
    return value;
  };
}
export function fixtureCoordinate(source,expectedHost){
  const url=new URL(source.url);
  if(url.protocol!=='http:'||url.username||url.password||url.search||url.hash||url.hostname!==expectedHost||url.port!=='9080'
      ||!/^\/[a-z0-9][a-z0-9_-]*\.git$/.test(url.pathname)||!/^[a-f0-9]{40}$/.test(source.commit)
      ||source.ref!=='tag:upgrade-'+source.commit.slice(0,16))throw Error('only the current generated public Git fixture can be probed');
  return {url:source.url,host:url.hostname,port:9080,path:url.pathname,ref:source.ref,git_ref:'refs/tags/'+source.ref.slice(4),commit:source.commit};
}
export function probeFixture(source,expectedHost,container,execute=spawnSync){
  const fixture=fixtureCoordinate(source,expectedHost);
  const git=['git','-c','credential.helper=','-c','http.extraHeader=','ls-remote','--exit-code',fixture.url,fixture.git_ref];
  const http=['curl','--fail','--silent','--show-error','--connect-timeout','5','--max-time','15','--output','/dev/null','--write-out','%{http_code}',fixture.url+'/info/refs?service=git-upload-pack'];
  const commands=[['host',git,http],['standalone',['docker','exec','-e','GIT_TERMINAL_PROMPT=0',container,...git],['docker','exec',container,...http]],
    ['rbd-chaos',['docker','exec',container,'/bin/k3s','kubectl','-n','rbd-system','exec','daemonset/rbd-chaos','--',...git],['docker','exec',container,'/bin/k3s','kubectl','-n','rbd-system','exec','daemonset/rbd-chaos','--',...http]]];
  const probes=commands.map(([location,args,httpArgs])=>{
    const result=execute(args[0],args.slice(1),{encoding:'utf8',timeout:30000,maxBuffer:65536,env:{...process.env,GIT_TERMINAL_PROMPT:'0',GIT_CONFIG_GLOBAL:'/dev/null',GIT_CONFIG_NOSYSTEM:'1'}});
    const response=execute(httpArgs[0],httpArgs.slice(1),{encoding:'utf8',timeout:20000,maxBuffer:65536});
    const refs=String(result.stdout??'').split('\n').map(s=>s.trim().split(/\s+/));
    return {location,exit_code:Number.isInteger(result.status)?result.status:null,
      tag_and_commit_match:result.status===0&&refs.some(([sha,ref])=>sha===fixture.commit&&ref===fixture.git_ref),
      HTTP_exit_code:Number.isInteger(response.status)?response.status:null,HTTP_status:/^\d{3}$/.test(String(response.stdout??''))?Number(response.stdout):null,
      reason:result.status===0?'none':reasonCategory(result.stderr),
      ...(typeof result.error?.code==='string'&&/^[A-Z_]+$/.test(result.error.code)?{process_error:result.error.code}:{})};
  });
  return {fixture:{host:fixture.host,port:fixture.port,path:fixture.path,ref:fixture.ref,commit:fixture.commit},
    diagnostic_only:true,probes,raw_stdout_stderr_exported:false};
}
