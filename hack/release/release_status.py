"""Read one exact intent, producer handoff and publication run; never dispatch."""
import argparse
import json
import os
import subprocess
from pathlib import Path
import sys

from dev_build_proof import canonical,require,sha
from offline_sdk_candidates import artifact_files


SUCCESS_STATES=('test_verified','offline_test_verified','production_verified')


class ReadOnlyAPI:
    """Use gh's existing login without extracting or exposing its credential."""
    def download(self,path,limit):
        require(path.startswith('repos/')and'\\'not in path and'..'not in path.split('/'),'invalid read-only API path')
        done=subprocess.run(['gh','api','-X','GET','-H','X-GitHub-Api-Version: 2026-03-10',path],
            capture_output=True,timeout=120)
        require(done.returncode==0,'authenticated read-only metadata request failed')
        require(len(done.stdout)<=limit,'read-only metadata exceeds declared bound');return done.stdout
    def __call__(self,method,path,body=None,missing=False):
        require(method=='GET'and body is None,'status API cannot perform mutations')
        try:return json.loads(self.download(path,16*1024**2))
        except ValueError:
            if missing:
                done=subprocess.run(['gh','api','-X','GET','--silent',path],capture_output=True,timeout=45)
                if done.returncode!=0 and b'HTTP 404'in done.stderr:return None
            raise


def artifact_document(run,name,file,resolver,repository):
    items=resolver.api('/repos/'+repository+'/actions/runs/'+str(run['id'])+'/artifacts?per_page=100').get('artifacts',[])
    matches=[row for row in items if row.get('name')==name]
    require(len(matches)==1,'exact trace Artifact unavailable; do not guess another run')
    item=matches[0]
    require(item.get('workflow_run',{}).get('id')==run['id']
        and item['workflow_run'].get('head_sha')==run['head_sha'],'original trace Artifact source differs')
    return json.loads(artifact_files(item,repository,resolver)[file])


def publication_state(run,jobs,trace,mode,pending_environments=()):
    if run.get('status')=='completed'and run.get('conclusion')!='success':
        return 'cancelled'if run.get('conclusion')=='cancelled'else'failed'
    def job(name):
        rows=[j for j in jobs if j.get('name')==name or j.get('name','').endswith(' / '+name)]
        return rows[0]if len(rows)==1 else{}
    if run.get('status')!='completed':
        if trace and trace.get('ready')is True:
            first=job('release-after-offline');second=job('publish')
            if'release-go'in pending_environments:return 'approval1_waiting'
            if first.get('conclusion')=='success'and'release-publish'in pending_environments:return 'approval2_waiting'
        return 'offline_pending'
    require(trace is not None and trace.get('mode')==mode,'successful run has no matching immutable trace')
    if trace.get('ready')is not True:
        return 'test_planned'if mode=='test'and trace.get('state')=='planned'else'planned'
    if mode=='test':return 'offline_test_verified'
    require(all(job(name).get('status')=='completed'and job(name).get('conclusion')=='success'
        for name in('release-after-offline','publish','verify')),'offline success alone is not formal publication success')
    return 'production_verified'


def status(state,mode,api,resolver,repository):
    require(state['mode']==mode,'requested mode differs from the original immutable intent')
    result={'schema_version':1,'kind':'rainbond-release-status','intent_id':state['id'],'mode':mode,
        'journal_phase':state['phase'],'status':state['phase'],'success':False,
        'original_request_run_id':state['origin_run_id'],'reviews':state.get('candidate',{}).get('reviews')if state.get('candidate')else None,
        'producer_run':None,'publication_run':None,'offline_trace':None,'formal_release':False,'customer_deployed':False}
    if state.get('candidate'):
        reviews={}
        for role,number in state['candidate'].get('reviews',{}).items():
            if not number:reviews[role]='not_required';continue
            repo=repository if role=='rainbond'else'goodrain/rainbond-console'
            row=api('GET','repos/'+repo+'/pulls/'+str(number))
            reviews[role]='merged'if row.get('merged')else row.get('state','unverified')
        result['review_statuses']=reviews
    if state['phase']=='test_verified':
        import release_entry
        release_entry.verify_current_e2e(api,state)
        result.update(status='test_verified',success=True,scope='exact E2E and restoration; no8role platform tag or formal publication')
        return result
    effect=state.get('effect');delivery=state.get('delivery',{})
    formal=state['phase']=='formal_handoff'or(effect and effect.get('kind')=='release'and delivery.get('effect_id')==effect.get('id'))
    if not formal or not delivery.get('run_id'):return result
    id=int(delivery['run_id']);run=resolver.api('/repos/'+repository+'/actions/runs/'+str(id))
    require(run.get('id')==id and run.get('path','').split('@')[0]=='.github/workflows/release.yml'
        and run.get('repository',{}).get('full_name')==repository,'original producer run identity differs')
    result['producer_run']={k:run.get(k)for k in('id','run_attempt','status','conclusion','head_sha','html_url')}
    if run.get('status')!='completed':result['status']='producer_pending';return result
    if run.get('conclusion')!='success':result['status']='failed';return result
    handoff=artifact_document(run,'release-offline-handoff-'+str(id)+'.'+str(run['run_attempt']),'handoff.json',resolver,repository)
    require(handoff.get('kind')=='rainbond-release-handoff'and handoff.get('intent_id')==state['id']
        and handoff['parent']['run_id']==id and handoff['parent']['attempt']==run['run_attempt']
        and handoff['parent']['source_sha']==run['head_sha'],'original producer handoff binding differs')
    child_id=handoff['publication']['run_id'];child=resolver.api('/repos/'+repository+'/actions/runs/'+str(child_id))
    require(child.get('id')==child_id and child.get('path','').split('@')[0]=='.github/workflows/release-publish.yml'
        and child.get('repository',{}).get('full_name')==repository and child.get('head_sha')==run['head_sha'],
        'actual returned publication run source differs')
    result['publication_run']={k:child.get(k)for k in('id','run_attempt','status','conclusion','head_sha','html_url')}
    base='/repos/'+repository+'/actions/runs/'+str(child_id)+'/attempts/'+str(child['run_attempt'])
    jobs=[]
    for page in range(1,11):
        rows=resolver.api(base+'/jobs?per_page=100&page='+str(page)).get('jobs',[])
        require(isinstance(rows,list)and len(jobs)+len(rows)<=500,'actual publication job list exceeds bound');jobs+=rows
        if len(rows)<100:break
    trace=None;pending=[]
    if child.get('status')!='completed':
        rows=resolver.api('/repos/'+repository+'/actions/runs/'+str(child_id)+'/pending_deployments')
        require(isinstance(rows,list),'actual pending environment response differs')
        pending=[r.get('environment',{}).get('name')for r in rows]
        result['pending_environments']=pending
    try:
        trace=artifact_document(child,'release-offline-trace-'+str(child_id)+'.'+str(child['run_attempt']),'trace.json',resolver,repository)
        require(trace.get('intent_id')==state['id']and trace.get('handoff_id')==handoff['handoff_id']
            and trace.get('caller',{}).get('run_id')==child_id and trace['caller']['source_sha']==child['head_sha'],
            'original child trace correlation differs')
        result['offline_trace']=trace
    except ValueError:
        if child.get('status')=='completed'and child.get('conclusion')=='success':raise
    result['status']=publication_state(child,jobs,trace,mode,pending)
    result['success']=result['status']in SUCCESS_STATES
    result['formal_release']=result['status']=='production_verified'
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--version',required=True)
    p.add_argument('--mode',choices=('test','production'),required=True)
    p.add_argument('--repository',default=os.environ.get('GITHUB_REPOSITORY','goodrain/rainbond'))
    p.add_argument('--work',default='work/release-status');a=p.parse_args()
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
    import release_entry,release_intent,offline_inputs
    api=ReadOnlyAPI()
    id=release_intent.create(a.version,a.repository,'1',mode=a.mode)['id']
    record=release_entry.Journal(api,a.repository,id).load()
    if record is None:value={'intent_id':id,'mode':a.mode,'status':'not_started','success':False}
    else:
        reader=offline_inputs.Resolver(a.work,os.environ,api=lambda path:api('GET',path.lstrip('/')))
        if callable(getattr(api,'download',None)):
            reader.artifact_zip=lambda repository,id,limit:api.download('repos/'+repository+'/actions/artifacts/'+str(id)+'/zip',limit)
        value=status(record['state'],a.mode,api,reader,a.repository)
    print(json.dumps(value,sort_keys=True,ensure_ascii=False))


if __name__=='__main__':
    try:main()
    except(ValueError,OSError,KeyError,RuntimeError)as error:
        print(json.dumps({'status':'unverified','success':False,'reason_type':type(error).__name__},sort_keys=True))
        raise SystemExit(2)from None
