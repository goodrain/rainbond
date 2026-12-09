"""Read credential routing and status-only capability checks for fixed E2E source."""
import argparse
import json
import os
from pathlib import Path
import urllib.error
import urllib.request

REPOSITORY='goodrain/rainbond-e2e-tests'
FIXED_COMMITS=('64a5ed668df78fc027fe71fc5e0d21c2bf9baf46','9cdfdc43bd4a930b18839a1fd4dd844bee59338f')


def credentials(environment):
    names=('GITHUB_TOKEN','GH_TOKEN')if environment.get('GITHUB_REPOSITORY')==REPOSITORY else('E2E_READ_TOKEN',)
    result=[]
    for name in names:
        value=environment.get(name)
        if not value:continue
        if not isinstance(value,str)or len(value)>8192 or any(c in value for c in('\n','\r','\x00')):
            raise ValueError('configured E2E read credential is invalid')
        result.append((name,value))
    return result


def read_credential(environment):
    values=credentials(environment)
    if not values:raise ValueError('configured E2E_READ_TOKEN is missing; fixed private E2E source read remains blocked')
    return values[0]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def http_status(path,credential):
    allowed={'/repos/'+REPOSITORY,'/repos/'+REPOSITORY+'/git/matching-refs/heads/',
        *('/repos/'+REPOSITORY+'/git/commits/'+sha for sha in FIXED_COMMITS)}
    if path not in allowed:raise ValueError('E2E capability probe path is not fixed')
    request=urllib.request.Request('https://api.github.com'+path,headers={
        'Authorization':'Bearer '+credential,'Accept':'application/vnd.github+json','X-GitHub-Api-Version':'2022-11-28',
        'User-Agent':'rainbond-fixed-private-source-capability'})
    try:
        # No response data is read, persisted or exported. Redirects never carry
        # this credential to another repository or host.
        with urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(request,timeout=20)as response:
            return response.status
    except urllib.error.HTTPError as error:
        status=error.code;error.close();return status
    except (OSError,TimeoutError):return None


def classify(statuses):
    repository=statuses['repository'];contents=statuses['git_contents'];fixed=statuses['fixed_commits']
    values=[repository,contents,*fixed.values()]
    if 401 in values:return 'credential_not_authenticated'
    if contents==200:
        return 'contents_and_fixed_refs_readable'if all(v==200 for v in fixed.values())else'contents_readable_fixed_ref_unavailable'
    if 403 in values:return 'repository_policy_or_permission_denied'
    if any(v in(301,302,307,308)for v in values):return 'repository_redirect_not_followed'
    if all(v==404 for v in values):return 'repository_or_read_capability_unavailable'
    if repository==200:return 'repository_visible_git_contents_unconfirmed'
    if any(v is None or v>=500 for v in values):return 'transport_or_service_unavailable'
    return 'read_capability_unconfirmed'


def probe(environment,status=http_status):
    available=credentials(environment);records=[]
    for name,value in available:
        statuses={'repository':status('/repos/'+REPOSITORY,value),'git_contents':status('/repos/'+REPOSITORY+'/git/matching-refs/heads/',value),
            'fixed_commits':{sha:status('/repos/'+REPOSITORY+'/git/commits/'+sha,value)for sha in FIXED_COMMITS}}
        records.append({'credential_reference':name,'http_statuses':statuses,'classification':classify(statuses)})
    return {'schema_version':1,'kind':'fixed-private-E2E-read-capability','repository':REPOSITORY,
        'preferred_credential_reference':available[0][0]if available else None,'configured':bool(available),'capabilities':records,
        'response_data_exported':False,'private_source_fetched':False,'SSO_policy_determined':False}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',required=True);args=parser.parse_args()
    env=os.environ
    if env.get('RUNNER_ENVIRONMENT')!='github-hosted'or env.get('GITHUB_REPOSITORY')not in('goodrain/rainbond',REPOSITORY):
        raise SystemExit('fixed private capability check requires the official ephemeral runner')
    report=probe(env);path=Path(args.output);path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    path.write_text(json.dumps(report,sort_keys=True,indent=2)+'\n');path.chmod(0o600)
    if not report['capabilities']or report['capabilities'][0]['classification']!='contents_and_fixed_refs_readable':
        raise SystemExit('fixed E2E source read capability unavailable; see status-only evidence')


if __name__=='__main__':main()
