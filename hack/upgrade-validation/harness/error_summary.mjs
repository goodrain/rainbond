// Fixed metadata only: never serialize response bodies, source frames or auth.
const files = new Set(['upgrade.spec.mjs','client.ts','source-build.api.ts','components.api.ts','apps.api.ts','lifecycle.api.ts']);
const types = new Set(['Error','TypeError','ApiError','TimeoutError','AssertionError']);
export function safeScalar(value) {
  if (value === null || typeof value === 'boolean' || typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && (/^(?:amd64|arm64|verified|unknown|updating|cnb|slug|passed|failed)$/.test(value)
      || /^(?:go|v)?\d+(?:\.\d+){0,3}(?:[-+]\d+)?$/.test(value))) return value;
  return {type:typeof value,redacted:true};
}
export function errorSummary(error, context={}) {
  const message=String(error?.message??'');
  const rawType=error?.name??message.match(/^([A-Za-z]+Error):/)?.[1];
  const value={error_type:types.has(rawType)?rawType:'Error'};
  for(const key of ['phase','operation','component'])
    if(typeof context[key]==='string'&&/^[A-Za-z0-9_.-]{1,100}$/.test(context[key]))value[key]=context[key];
  if(typeof context.endpoint_pattern==='string'&&/^(GET|POST|PUT) \/console\/[A-Za-z0-9_/{}/.-]+$/.test(context.endpoint_pattern))value.endpoint_pattern=context.endpoint_pattern;
  const status=error?.status??error?.statusCode;
  if(Number.isInteger(status)&&status>=100&&status<=599)value.http_status=status;
  if(Number.isInteger(error?.body?.code))value.business_code=error.body.code;
  const reason=String(error?.body?.msg_show??error?.body?.msg??message);
  const categories=[['route_not_found',/not found|404|不存在/i],['authentication',/unauthori[sz]ed|登录|认证/i],
    ['permission',/forbidden|权限/i],['parameter_validation',/param|参数|字段|invalid/i],
    ['source_repository',/git|repository|仓库|代码地址/i],['runtime_policy',/runtime|运行时|版本|disabled|禁用/i],
    ['timeout',/timed?\s*out|timeout|超时/i],['assertion',/expect\(|assert/i]];
  value.category=categories.find(([,pattern])=>pattern.test(reason))?.[0]??'unclassified';
  const missing=message.match(/\b(createSourceComponent|runCheck|getComponentDetail|applyLowResources|waitComponentStatus) is not a function\b/);
  if(missing)value.missing_fixed_method=missing[1];
  const matcher=error?.matcherResult;
  if(matcher&&typeof matcher==='object') {
    value.assertion={expected:safeScalar(matcher.expected),actual:safeScalar(matcher.actual)};
    if(typeof matcher.name==='string'&&/^to[A-Za-z]{1,40}$/.test(matcher.name))value.assertion.matcher=matcher.name;
  }
  value.frames=[];
  for(const line of String(error?.stack??'').split('\n')) {
    const frame=line.match(/\bat\s+([A-Za-z0-9_.$<> ]+)\s+\((?:.*[/\\])?([^/\\():]+):(\d+):(\d+)\)/);
    if(frame&&files.has(frame[2]))value.frames.push({function:frame[1].trim(),file:frame[2],line:Number(frame[3]),column:Number(frame[4])});
    if(value.frames.length===6)break;
  }
  if(error?.location&&files.has(String(error.location.file??'').split(/[/\\]/).at(-1))&&Number.isInteger(error.location.line))
    value.location={file:String(error.location.file).split(/[/\\]/).at(-1),line:error.location.line};
  return value;
}
