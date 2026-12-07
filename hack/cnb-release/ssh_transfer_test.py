import hashlib,json,os,shlex,subprocess,sys,tempfile,threading,unittest
from pathlib import Path
from unittest.mock import patch

import namespace
import server_archive
import ssh_transfer

HERE=Path(__file__).parent


class ParallelTransferTests(unittest.TestCase):
    def test_four_bounded_independent_digests_share_budget_lease_and_strip_child_secrets(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();home=root/'home';home.mkdir(mode=0o700)
            context={'release':'v0.0.1-release','snapshot':'1'*16,'run_id':'123456789','attempt':1,'source':'a'*40}
            shared,cache,task=namespace.paths(context,home);data=root/'data';data.mkdir();rows=[]
            for number in range(7):
                body=hashlib.shake_256(str(number).encode()).digest(150000);path=data/('file'+str(number));path.write_bytes(body)
                rows.append({'path':path.name,'sha256':hashlib.sha256(body).hexdigest(),'size':len(body)})
            plan=root/'plan.json';plan.write_text(json.dumps({'schema_version':1,'files':rows}));plan_sha=namespace.sha(plan)
            reservation='1'*64;files={row['sha256']:row['size']for row in rows}
            budget={'reservation_id':reservation,'files':files,'maximum_parallel_files':4,'available_bytes':4*1024**3,'required_transfer_live_bytes':2*1024**3,'required_package_live_bytes':3*1024**3}
            actual_popen=subprocess.Popen;guard=threading.Lock();counts={'active':0,'maximum':0};environments=[]
            class Process:
                def __init__(self,actual):self.actual=actual;self.reaped=False;self.stdin=actual.stdin;self.stdout=actual.stdout;self.pid=actual.pid
                def poll(self):return self.actual.poll()
                def wait(self,**kwargs):
                    code=self.actual.wait(**kwargs)
                    with guard:
                        if not self.reaped:counts['active']-=1;self.reaped=True
                    return code
            def spawn(command,**kwargs):
                args=shlex.split(command[-1]);self.assertEqual(args[:4],['python3','-I','-B','-c']);self.assertIn('--reservation',args)
                with guard:
                    counts['active']+=1;counts['maximum']=max(counts['maximum'],counts['active']);environments.append(dict(kwargs['env']))
                return Process(actual_popen([sys.executable,*args[1:],'--root',str(cache),'--reserve-bytes','0'],**kwargs))
            settings=dict(HOST='fixture.invalid',PORT='1',USER='fixture',PASSWORD='test-only-placeholder');lookup=subprocess.CompletedProcess([],0,stdout=b'public key matched\n')
            with server_archive.pack_lock(shared):
                namespace.reserve_marker(shared,{'schema_version':1,'reservation_id':reservation,'owner_pid':os.getpid(),'context':context,'files':files,
                    'manifest_sha256':'2'*64,'incoming_bytes':sum(files.values()),'reserve_bytes':1024**3})
                with patch.object(ssh_transfer.auth,'credentials',return_value=(settings,'[fixture.invalid]:1','public-test-key')),patch.object(subprocess,'run',return_value=lookup),patch.object(subprocess,'Popen',side_effect=spawn):
                    result=ssh_transfer.transfer(plan,plan_sha,data,HERE/'ssh_receiver.py',namespace.sha(HERE/'ssh_receiver.py'),
                        {'PATH':os.defpath,'TOS_SECRET_KEY':'must-not-inherit'},reservation=reservation,maximum_parallel=4,budget=budget,timeout=10)
            self.assertEqual(counts['active'],0);self.assertGreater(counts['maximum'],1);self.assertLessEqual(counts['maximum'],4)
            self.assertTrue(all(set(env)=={'PATH','LC_ALL','SSHPASS'}for env in environments))
            self.assertEqual(result['uploaded_bytes'],sum(files.values()))
            for row in rows:self.assertEqual(namespace.sha(cache/'blobs/sha256'/row['sha256']),row['sha256'])
    def test_parallel_without_matching_global_budget_rejects_before_credentials(self):
        with tempfile.TemporaryDirectory()as temporary:
            root=Path(temporary).resolve();body=b'public';(root/'data').write_bytes(body);plan=root/'plan';plan.write_text(json.dumps({'schema_version':1,'files':[{'path':'data','sha256':hashlib.sha256(body).hexdigest(),'size':len(body)}]}))
            with patch.object(ssh_transfer.auth,'credentials')as access,self.assertRaises(ValueError):
                ssh_transfer.transfer(plan,namespace.sha(plan),root,HERE/'ssh_receiver.py',namespace.sha(HERE/'ssh_receiver.py'),{},maximum_parallel=4)
            access.assert_not_called()
