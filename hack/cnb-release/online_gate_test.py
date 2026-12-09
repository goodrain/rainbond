import copy
import hashlib
import json
import unittest

import online_gate as gate


def fixture(number=1):
    lock=gate.canonical({'release':'v6.11.'+str(number)+'-release','snapshot':str(number)*16})
    manifest=gate.canonical({'release':'v6.11.'+str(number)+'-release','snapshot':str(number)*16,
        'lock_sha256':gate.sha(lock),'smoke_architectures':['amd64','arm64'],
        'buildkit_smoke':{a:{'fixture_native_result':a,'round':number}for a in gate.ARCHES}})
    source={'id':str(700+number),'attempt':1,'source':str(number)*40}
    state={'id':str(number)*64,'version':'v6.11.'+str(number)+'-release',
        'candidate':{'manifest_sha256':gate.sha(manifest),'producer':source},'lock':{'sha256':gate.sha(lock)}}
    run={'id':700+number,'run_attempt':1,'head_sha':source['source'],'path':'.github/workflows/release.yml',
         'head_branch':'main','event':'workflow_dispatch','repository':{'full_name':'goodrain/rainbond'},
         'status':'completed','conclusion':'success'}
    jobs=[{'id':number*100+i,'run_id':700+number,'run_attempt':1,'head_sha':source['source'],
        'name':'prepare / smoke-'+arch+' / smoke','status':'completed','conclusion':'success',
        'steps':[{'name':name,'status':'completed','conclusion':'success'}for name in gate.REQUIRED_STEPS]}
        for i,arch in enumerate(gate.ARCHES,1)]
    def api(method,path):return {'jobs':jobs}if'/jobs?'in path else run
    return state,{'manifest.json':manifest,'lock.json':lock},run,jobs,api


class OnlineGateTests(unittest.TestCase):
    def test_two_rounds_generate_different_current_gates_and_original_job_records(self):
        values=[]
        for number in(1,2):
            state,files,run,jobs,api=fixture(number);before=copy.deepcopy((state,files,run,jobs))
            build,records=gate.capture(state,files,api,verify=lambda value:True)
            ref={'kind':'github_artifact','repository':'goodrain/rainbond','run_id':900+number,'attempt':1,
                 'artifact_id':1000+number,'name':'online-records-'+str(number),'file':'records.json',
                 'sha256':gate.sha(gate.canonical(records)),'size':len(gate.canonical(records))}
            result=gate.make_gate(build,ref)
            self.assertEqual(result['online_manifest_sha256'],gate.sha(files['manifest.json']))
            self.assertEqual(result['lock_sha256'],gate.sha(files['lock.json']))
            self.assertEqual(result['successful_jobs'],{'native-security/'+a:jobs[i]['id']for i,a in enumerate(gate.ARCHES)})
            self.assertEqual((state,files,run,jobs),before);values.append(result)
        self.assertNotEqual(values[0]['producer_records']['sha256'],values[1]['producer_records']['sha256'])
        self.assertNotEqual(values[0]['online_manifest_sha256'],values[1]['online_manifest_sha256'])

    def test_failed_scan_native_job_wrong_attempt_or_source_never_emits_gate(self):
        for change in('scan','engine','job','attempt','source','missing','duplicate'):
            state,files,run,jobs,api=fixture()
            if change=='scan':jobs[0]['steps'][1]['conclusion']='failure'
            if change=='engine':jobs[0]['steps'][0]['conclusion']='failure'
            if change=='job':jobs[1]['conclusion']='failure'
            if change=='attempt':jobs[1]['run_attempt']=2
            if change=='source':run['head_sha']='f'*40
            if change=='missing':jobs.pop()
            if change=='duplicate':jobs.append(copy.deepcopy(jobs[0]))
            before=copy.deepcopy((run,jobs))
            with self.subTest(change=change),self.assertRaises(ValueError):gate.capture(state,files,api,verify=lambda value:True)
            self.assertEqual((run,jobs),before)

    def test_original_parent_failure_is_retained_when_only_unrelated_job_failed(self):
        state,files,run,jobs,api=fixture();run['conclusion']='failure'
        build,records=gate.capture(state,files,api,verify=lambda value:True)
        self.assertEqual(records['run']['conclusion'],'failure')
        self.assertEqual(build['producer']['run_id'],run['id'])

    def test_wrong_current_manifest_lock_and_rejected_online_acceptance_stop_before_API(self):
        for change in('manifest','lock','acceptance'):
            state,files,_,_,_=fixture()
            if change=='manifest':files['manifest.json']+=b' '
            if change=='lock':files['lock.json']+=b' '
            with self.subTest(change=change),self.assertRaises(ValueError):
                gate.capture(state,files,lambda *args:self.fail('must fail before API'),verify=lambda value:change!='acceptance')


if __name__=='__main__':unittest.main()
