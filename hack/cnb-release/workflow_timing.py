#!/usr/bin/env python3
"""Whole-run numbered UTC step durations from GitHub metadata, with overlap preserved."""
import argparse,datetime,json,os,re
from pathlib import Path
from urllib.request import Request,urlopen


def epoch(value):
    if value is None:return None
    parsed=datetime.datetime.fromisoformat(value.replace('Z','+00:00'))
    if parsed.tzinfo is None:raise ValueError('UTC timestamp required')
    return int(parsed.timestamp()*1000)


def label(value):
    if not isinstance(value,str)or len(value)>160 or '://'in value or any(ord(char)<32 for char in value):return 'workflow step'
    return value.replace('|','/')


def collect(run_id,attempt,fetch):
    if type(run_id)is not int or run_id<1 or type(attempt)is not int or attempt<1:raise ValueError('current run identity required')
    run=fetch('actions/runs/'+str(run_id)+'/attempts/'+str(attempt))
    if run.get('id')!=run_id or run.get('run_attempt')!=attempt or run.get('repository',{}).get('full_name')!='goodrain/rainbond':raise ValueError('workflow timing source differs')
    jobs=[]
    for page in range(1,6):
        result=fetch('actions/runs/'+str(run_id)+'/attempts/'+str(attempt)+'/jobs?per_page=100&page='+str(page))
        rows=result.get('jobs',[])
        if not isinstance(rows,list):raise ValueError('workflow timing job list differs')
        jobs.extend(rows)
        if len(rows)<100:break
    if len(jobs)>500:raise ValueError('workflow timing job bound exceeded')
    values=[];last=epoch(run.get('run_started_at')or run['created_at']);started=last
    for job in sorted(jobs,key=lambda row:(row.get('started_at')or'',row['id'])):
        if job.get('run_id')!=run_id or job.get('run_attempt')!=attempt or job.get('head_sha')!=run['head_sha']:raise ValueError('job timing source differs')
        for step in job.get('steps',[]):
            begin=epoch(step.get('started_at'));end=epoch(step.get('completed_at'))
            if begin is not None:last=max(last,begin)
            if end is not None:last=max(last,end)
            values.append({'job':label(job.get('name')),'step':label(step.get('name')),'step_number':step.get('number'),
                'started_at_epoch_ms':begin,'finished_at_epoch_ms':end,'duration_ms':None if begin is None or end is None else max(0,end-begin),
                'conclusion':step.get('conclusion')if step.get('conclusion')in('success','failure','cancelled','skipped')else'pending'})
    return {'schema_version':1,'run_id':run_id,'attempt':attempt,'workflow_started_at_epoch_ms':started,'observed_until_epoch_ms':last,
        'elapsed_wall_ms':max(0,last-started),'run_state':run.get('conclusion')or'in_progress','steps':values,
        'accounting':'parallel jobs and nested phases overlap; their durations are not summed as end-to-end elapsed time'}


def write_summary(value,path):
    with Path(path).open('a')as output:
        output.write('Full preparation numbered step durations\n\n| # | Job / step | Start UTC epoch ms | End UTC epoch ms | Duration ms | Result |\n|---:|---|---:|---:|---:|---|\n')
        for index,row in enumerate(value['steps'],1):output.write('| '+str(index)+' | '+row['job']+' / '+row['step']+' | '+str(row['started_at_epoch_ms'])+' | '+str(row['finished_at_epoch_ms'])+' | '+str(row['duration_ms'])+' | '+row['conclusion']+' |\n')
        output.write('\nElapsed observed workflow wall time: '+str(value['elapsed_wall_ms'])+' ms. '+value['accounting']+'\n')


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',required=True);args=parser.parse_args()
    try:
        token=os.environ.get('GH_TOKEN','')
        def fetch(path):
            request=Request('https://api.github.com/repos/goodrain/rainbond/'+path,headers={'Accept':'application/vnd.github+json','Authorization':'Bearer '+token})
            with urlopen(request,timeout=60)as response:return json.load(response)
        value=collect(int(os.environ['GITHUB_RUN_ID']),int(os.environ['GITHUB_RUN_ATTEMPT']),fetch)
        Path(args.output).write_text(json.dumps(value,sort_keys=True)+'\n');write_summary(value,os.environ['GITHUB_STEP_SUMMARY']);return 0
    except BaseException:print('{"stage":"workflow_timing_unavailable","exit_code":2}');return 2


if __name__=='__main__':raise SystemExit(main())
