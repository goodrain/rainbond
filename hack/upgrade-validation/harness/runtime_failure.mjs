// Only fixed diagnoses from this run's public HTTP fixture; no original log text.
const rules=[
  ['JAR_NOT_FOUND',/unable to access jarfile/i],
  ['JAR_MAIN_MANIFEST_MISSING',/no main manifest attribute/i],
  ['JAVA_MAIN_CLASS_MISSING',/could not find or load main class|classnotfoundexception/i],
  ['JAVA_HTTP_MODULE_MISSING',/noclassdeffounderror:\s*(?:com\/sun\/net\/httpserver|com\.sun\.net\.httpserver)/i],
  ['JAVA_CLASS_VERSION_UNSUPPORTED',/unsupportedclassversionerror/i],
  ['JVM_MEMORY_CONFIGURATION',/unable to calculate memory|memory calculation|insufficient memory|could not reserve enough space/i],
  ['JVM_OUT_OF_MEMORY',/outofmemoryerror|cannot allocate memory/i],
  ['PORT_BIND_FAILED',/address already in use|bindexception|permission denied.*bind/i],
];
const reasons=new Set(['CrashLoopBackOff','Error','Completed','OOMKilled','ContainerCannotRun','RunContainerError','ImagePullBackOff','ErrImagePull']);
export function runtimeFailureSummary(pods,logs){
  const state=value=>{
    const result={};if(!value||typeof value!=='object')return result;
    if(typeof value.reason==='string')result.reason=reasons.has(value.reason)?value.reason:'other';
    for(const key of ['exitCode','signal'])if(Number.isInteger(value[key]))result[key]=value[key];
    return result;
  };
  return {diagnostic_only:true,pods:pods.slice(0,4).map(p=>({
    phase:['Pending','Running','Succeeded','Failed','Unknown'].includes(p.status?.phase)?p.status.phase:'Unknown',
    containers:(p.status?.containerStatuses??[]).slice(0,4).map(c=>({ready:c.ready===true,
      restarts:Number.isInteger(c.restartCount)?c.restartCount:0,
      current:Object.fromEntries(['waiting','running','terminated'].filter(k=>c.state?.[k]).map(k=>[k,state(c.state[k])])),
      previous:state(c.lastState?.terminated)}))})),
    log_tails:logs.slice(0,8).map(row=>({stream:row.stream==='previous'?'previous':'current',readable:typeof row.text==='string',
      bounded_bytes:typeof row.text==='string'?Buffer.byteLength(row.text):0,
      error_categories:typeof row.text==='string'?rules.filter(([,pattern])=>pattern.test(row.text)).map(([name])=>name):[]}))};
}
