export const roles = ['rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-worker'];
export function validateImages(images) {
  if (!images || typeof images !== 'object' || Array.isArray(images) || Object.keys(images).sort().join() !== [...roles].sort().join()) throw Error('exact official four-role upgrade map required; MQ must be retained');
  for (const ref of Object.values(images)) if (typeof ref !== 'string' || !/^[a-z0-9][a-z0-9./_-]*:[A-Za-z0-9_.-]+@sha256:[a-f0-9]{64}$/.test(ref)) throw Error('candidate requires exact tag and digest');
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
