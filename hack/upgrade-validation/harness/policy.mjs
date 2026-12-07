export const roles = ['rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-mq', 'rbd-worker'];
// Export only fixed UI labels and component-state enums; unknown text stays private.
export function buildPanelSummary(value = {}) {
  const fixed = new Set(['构建源','构建参数','构建源配置','高级','Advanced','Advanced Settings','总览','Overview','Build source','Build Source','Build Parameters','Source Code','源码构建','Dockerfile','CNB','Slug','Maven','Gradle','npm','yarn','pnpm','JDK','JRE','OpenJDK']);
  const label = input => {
    if (typeof input !== 'string') return null;
    const text = input.trim().replace(/\s+/g,' ');
    return fixed.has(text) || /^(?:(?:OpenJDK|JDK|JRE|Node(?:\.js)?|Python|Go|PHP|\.NET)\s*)?(?:v|go)?[0-9]+(?:\.[0-9]+){0,3}(?:\s*(?:\(默认\)|（默认）|\(推荐\)|（推荐）|\(default\)))?$/.test(text) ? text : null;
  };
  const result = {source_heading_visible:value.source_heading_visible === true,active_tabs:[],active_menus:[],radios:[],unrecognized_radio_count:0,build_envs_http:[],component:{}};
  for(const text of (Array.isArray(value.active_tabs)?value.active_tabs:[]).slice(0,12)) {const safe=typeof text==='string'?text.trim():'';if(fixed.has(safe))result.active_tabs.push(safe);}
  for(const text of (Array.isArray(value.active_menus)?value.active_menus:[]).slice(0,12)) {const safe=typeof text==='string'?text.trim():'';if(fixed.has(safe))result.active_menus.push(safe);}
  for(const radio of (Array.isArray(value.radios)?value.radios:[]).slice(0,48)) {
    const safe=label(radio?.label);
    if(safe)result.radios.push({label:safe,checked:radio.checked===true,disabled:radio.disabled===true});
    else result.unrecognized_radio_count++;
  }
  const enums={status:['undeploy','closed','stopped','starting','running','stopping','failure','failed','unknown','unKnow','checking'],create_status:['creating','checking','checked','complete'],build_strategy:['cnb','slug','dockerfile']};
  const component=value.component?.service??value.component??{};
  for(const [key,accepted]of Object.entries(enums))if(accepted.includes(component[key]))result.component[key]=component[key];
  for(const response of (Array.isArray(value.build_envs_http)?value.build_envs_http:[]).slice(0,24))if(['GET','PUT'].includes(response?.method)&&Number.isInteger(response.status)&&response.status>=100&&response.status<=599)result.build_envs_http.push({method:response.method,status:response.status});
  if(['app-overview','create-check','create-setting','create-configPort','login','other'].includes(value.route_kind))result.route_kind=value.route_kind;
  for(const key of ['tab','componentTab','subTab'])if(['resource','overview','advancedSettings'].includes(value[key]))result[key]=value[key];
  return result;
}
export function validateImages(images) {
  if (!images || Object.keys(images).sort().join() !== [...roles].sort().join()) throw Error('exact official five-role upgrade map required');
  for (const ref of Object.values(images)) if (!/^[a-z0-9][a-z0-9./_-]*:[A-Za-z0-9_.-]+@sha256:[a-f0-9]{64}$/.test(ref)) throw Error('candidate requires exact tag and digest');
  return images;
}
export function expectedVersion(saved, policy, arch, hard = false) {
  if (!Array.isArray(policy.supported_architectures) || !policy.supported_architectures.includes(arch)) return {kind:'unsupported'};
  const available = policy.available_versions;
  if (!Array.isArray(available) || !Array.isArray(policy.allowed_versions)) throw Error('actual availability and allow policy required');
  if (available.includes(saved)) return policy.allowed_versions.includes(saved) ? {kind:'retained', version:saved} : {kind:'blocked', reason:'disabled'};
  if (hard) return {kind:'blocked', reason:'project-constraint'};
  if (policy.runtime_state !== 'verified' || !policy.runtime_identity) return {kind:'blocked', reason:'runtime-unverified'};
  const version = policy.default_version;
  if (!version || !available.includes(version) || !policy.allowed_versions.includes(version)) return {kind:'blocked', reason:'no-allowed-default'};
  return {kind:'fallback', version};
}

// Read the authoritative nested payload; never send its DTO wrapper back as an env.
export function buildEnvs(bean) {
  if (!bean || typeof bean !== 'object' || Array.isArray(bean)) throw Error('actual build settings missing');
  if (bean.build_env_dict && typeof bean.build_env_dict === 'object' && !Array.isArray(bean.build_env_dict)) return {...bean.build_env_dict};
  const metadata = new Set(['build_env_dict','build_strategy','cnb_version_policy','runtime_info']);
  return Object.fromEntries(Object.entries(bean).filter(([key])=>!metadata.has(key)));
}

export const runtimeAliases = {
  java:['BP_JVM_VERSION','BUILD_RUNTIMES','RUNTIMES'],
  python:['BP_CPYTHON_VERSION','BUILD_RUNTIMES','RUNTIMES'],
  golang:['BP_GO_VERSION','BUILD_GOVERSION','GOVERSION'],
  php:['BP_PHP_VERSION','BUILD_RUNTIMES','RUNTIMES'],
  nodejs:['CNB_NODE_VERSION','BP_NODE_VERSION','BUILD_RUNTIMES','RUNTIMES'],
  dotnet:['BP_DOTNET_FRAMEWORK_VERSION']
};

function canonical(value) {
  if(Array.isArray(value))return value.map(canonical);
  if(value && typeof value==='object')return Object.fromEntries(Object.keys(value).sort().map(key=>[key,canonical(value[key])]));
  return value;
}
export function changedParameters(before,after,language){
  const old=buildEnvs(before),current=buildEnvs(after),aliases=new Set(runtimeAliases[language]??[]);
  return Object.keys(old).filter(key=>!aliases.has(key)&&JSON.stringify(canonical(old[key]))!==JSON.stringify(canonical(current[key])));
}
export function changedCatalogPolicy(before,after){
  const key=row=>`${row.lang}/${row.version}/${row.build_strategy??'cnb'}`;
  const current=new Map(after.map(row=>[key(row),row]));
  return before.filter(old=>{
    const row=current.get(key(old));
    return !row || (old.show??old.is_show)!==(row.show??row.is_show) || old.is_allowed!==row.is_allowed;
  }).map(key);
}

export function businessReasonMatches(kind,text){
  const patterns={
    'project-constraint':/project constraint|代码选择的?运行时版本不支持|不满足.*项目.*约束|ErrRuntimeNotSupport/i,
    disabled:/not allowed by cnb version policy|被管理员禁止|administrator.*disabled|版本.*不允许/i,
    'administrator-disabled':/not allowed by cnb version policy|被管理员禁止|administrator.*disabled|版本.*不允许/i,
    'runtime-unverified':/runtime is updating|capability is unknown|身份尚未确认|正在更新/i,
    'no-allowed-default':/no (supported|allowed|unambiguous).*default|没有.*默认版本/i
  };
  return Boolean(patterns[kind]?.test(text));
}
