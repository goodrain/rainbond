"""Safe wall-time phase accounting. Values never include command lines or connection data."""
import contextlib,json,time

PHASES=frozenset(('source_verify','tool_download','ssh_bootstrap','ssh_connect','server_raw_plan','gha_raw_fetch',
    'disk_preflight','tosutil_handoff','crane_handoff','artifact_handoff','ssh_data_transfer','server_verify','raw_publication','server_pack','package_publication',
    'tos_stat','tos_server_copy','tos_put','tos_authenticated_readback','tos_public_readback','raw_metadata_publication','ready_metadata'))


class Log:
    def __init__(self,architecture,attempt,*,emit=None,clock=None,wall_clock=None,runner='gha'):
        if architecture not in('amd64','arm64','all')or type(attempt)is not int or attempt<1 or runner not in('gha','server'):raise ValueError('invalid phase context')
        self.architecture=architecture;self.attempt=attempt;self.emit=emit;self.clock=clock or time.monotonic;self.wall_clock=wall_clock or time.time;self.runner=runner;self.events=[];self.stack=[]
    def record(self,value):
        self.events.append(value)
        if self.emit:self.emit(value)
    @contextlib.contextmanager
    def phase(self,name,bytes=0):
        if name not in PHASES or type(bytes)is not int or bytes<0:raise ValueError('invalid safe phase metadata')
        started=self.clock();utc=int(self.wall_clock()*1000);parent=self.stack[-1]if self.stack else'root'
        base={'phase':name,'architecture':self.architecture,'attempt':self.attempt,'runner':self.runner,'parent_phase':parent,'started_at_epoch_ms':utc}
        self.record({**base,'state':'phase_started','bytes':bytes})
        counter={'bytes':bytes};ok=False;self.stack.append(name)
        try:yield counter;ok=True
        finally:
            self.stack.pop();finished=int(self.wall_clock()*1000)
            count=counter['bytes']
            if type(count)is not int or count<0:count=0;ok=False
            self.record({**base,'state':'phase_completed','finished_at_epoch_ms':finished,'duration_ms':max(0,int((self.clock()-started)*1000)),'bytes':count,'success':ok})
    def summary(self):
        rows=[item for item in self.events if item['state']=='phase_completed']
        return {'schema_version':1,'architecture':self.architecture,'attempt':self.attempt,'phase_wall_times':rows,
                'concurrency_note':'use outer elapsed phase for critical path; do not sum concurrent workers or both parent and nested TOS phases'}
    def write_summary(self,path):
        with open(path,'a')as stream:
            stream.write('CNB preparation phase durations\n\n| Step | Runner | Start UTC epoch ms | End UTC epoch ms | Duration ms | Bytes | Success |\n|---|---|---:|---:|---:|---:|---|\n')
            for row in self.summary()['phase_wall_times']:stream.write('| '+row['phase']+' | '+row['runner']+' | '+str(row['started_at_epoch_ms'])+' | '+str(row['finished_at_epoch_ms'])+' | '+str(row['duration_ms'])+' | '+str(row['bytes'])+' | '+str(row['success']).lower()+' |\n')
            stream.write('\n```json\n'+json.dumps(self.summary(),sort_keys=True)+'\n```\n')


def valid_event(value,architecture,attempt):
    if not isinstance(value,dict)or value.get('phase')not in PHASES or value.get('architecture')!=architecture or value.get('attempt')!=attempt:return False
    base={'phase','architecture','attempt','state','bytes','runner','parent_phase','started_at_epoch_ms'}
    if value.get('runner')not in('gha','server')or value.get('parent_phase')not in PHASES|{'root'} or type(value.get('started_at_epoch_ms'))is not int or value['started_at_epoch_ms']<0:return False
    if value.get('state')=='phase_started':expected=base
    elif value.get('state')=='phase_completed':
        expected=base|{'duration_ms','success','finished_at_epoch_ms'}
        if type(value.get('finished_at_epoch_ms'))is not int or value['finished_at_epoch_ms']<0:return False
        if type(value.get('duration_ms'))is not int or value['duration_ms']<0 or type(value.get('success'))is not bool:return False
    else:return False
    return set(value)==expected and type(value.get('bytes'))is int and value['bytes']>=0
