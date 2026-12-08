"""The normal native producer and later fetch preserve each actual gate binding."""
import copy
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))

import release_build_proof as build
import release_build_proof_test as native_fixture
import release_producer_contract as contract
import normal_release_adapter
import continuation_contract_test as c_fixture
from offline_per_run_test import Store,round_input,sdk_catalog,PerRunSourceTests


class BoundProducerInputTests(unittest.TestCase):
    def test_two_normal_native16_runs_export_and_fetch_their_own_gate_and_bound_source_capture(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d).resolve();store=Store(root);store.run(900)
            _,active=sdk_catalog(root,store);fixed=PerRunSourceTests().fixed();outputs=[]
            for number in(1,2):
                producer,refs,_,_=round_input(number,store,active)
                context,source_files=native_fixture.fixture();context=copy.deepcopy(context)
                context.update(intent_id=str(number)*64,release=producer['intent']['release'],version=producer['intent']['release'],
                    snapshot=producer['intent']['snapshot'],online_manifest_sha256=producer['online_manifest']['sha256'],
                    lock_sha256=producer['lock']['sha256'],online_gate_ref=producer['online_gates'])
                context['source_assets']['offline_sources']=fixed
                with patch.object(native_fixture,'fixture',return_value=(context,source_files)):
                    context,chosen,registry,_,_,jobs,env=native_fixture.ReleaseBuildProofTests().registry_fixture()
                id=800+number;env.update(GITHUB_RUN_ID=str(id),GITHUB_RUN_ATTEMPT='1',GITHUB_SHA='e'*40)
                for value in chosen.values():
                    value['record'].update(run_id=str(id),run_attempt=1,workflow_source='e'*40)
                    if value['record']['component']=='console':
                        value['record']['console_os_evidence']={'kind':'github_artifact','repository':'goodrain/rainbond','run_id':id,'attempt':1,
                            'artifact_id':id*1000+80,'name':'original-console-os','file':'console-os-'+value['record']['architecture']+'.json',
                            'sha256':build.sha(value['record']['architecture'].encode()),'size':1}
                    value['sha256']=build.sha(build.canonical(value['record']))
                for row in jobs:row.update(id=id*1000+row['id'],run_id=id,run_attempt=1,head_sha='e'*40)
                for arch in build.ARCHES:chosen['console',arch]['record']['nested_inputs']['offline_sources']=fixed
                aggregate={'id':id*1000+99,'name':'build / producer-receipt','run_id':id,'run_attempt':1,
                    'head_sha':'e'*40,'status':'completed','conclusion':'success'}
                store.run(id,head='e'*40,status='in_progress',conclusion=None,jobs=[*jobs,aggregate])
                original={'manifest.json':store.reader.read(producer['online_manifest']),'lock.json':store.reader.read(producer['lock']),
                    'state.json':build.canonical({'id':context['intent_id'],'binding_sha256':context['binding_sha256'],
                        'e2e':{'fixture_only':True},'online_gate_ref':producer['online_gates']})}
                current=root/('producer-'+str(number));current.mkdir();graph=current/'graph';parts=current/'parts'
                history=[{'record':v['record'],'sha256':build.sha(build.canonical(v['record']))}for v in chosen.values()]
                with patch.dict(os.environ,env,clear=True):
                    facts=contract.stage_graph(context,chosen,history,graph,current/'facts.json',
                        registry=lambda ctx,rows,save:build.registry_receipt(ctx,rows,registry,save),
                        jobs=lambda ctx,rows:build.native_jobs(ctx,rows,lambda path:store.api('/'+path)),
                        api=lambda path:store.api('/'+path),read=lambda repo,path,ref:original[path],resolver=store.reader)
                files={str(p.relative_to(graph)):p.read_bytes()for p in graph.rglob('*')if p.is_file()}
                graph_refs=store.add('actual-graph-'+str(number),files,run=id);one=next(iter(graph_refs.values()))
                graph_index={k:one[k]for k in('repository','run_id','attempt','artifact_id','name')}
                projection=contract.project_parts(facts,graph,parts,graph_index)
                for arch in build.ARCHES:
                    projected=json.loads((parts/('native-rainbond-'+arch+'.json')).read_bytes())
                    self.assertNotIn('console_os_evidence',projected)
                    self.assertEqual(projection['console_os_evidence'][arch],chosen['console',arch]['record']['console_os_evidence'])
                part_refs=store.add('actual-parts-'+str(number),{p.name:p.read_bytes()for p in parts.iterdir()},run=id)
                one=next(iter(part_refs.values()));part_index={k:one[k]for k in('repository','run_id','attempt','artifact_id','name')}
                pub_path=current/'release-provenance.json';pub=contract.finish(facts,graph,parts,pub_path,part_index)
                input_path=current/'offline-platform-inputs.json';inputs=build.load(input_path)
                final=store.add('release-producer-receipt-1',{'release-provenance.json':pub_path.read_bytes()},run=id)
                inputs['platform']['provenance']=final['release-provenance.json']
                reference={'schema_version':1,'repository':'goodrain/rainbond','run_id':str(id),'run_attempt':1,'workflow_source':'e'*40,
                    'artifact_id':final['release-provenance.json']['artifact_id'],'artifact_name':'release-producer-receipt-1',
                    'artifact_digest':store.artifacts[final['release-provenance.json']['artifact_id']]['digest'],
                    'file_name':'release-provenance.json','file_sha256':build.sha(pub_path.read_bytes()),'version':context['version'],
                    'offline_inputs':inputs,'binding_ref':build.load(current/'offline-binding-ref.json')}
                store.runs[id,1].update(status='completed',conclusion='success')
                def download(argv):
                    if argv[0]=='crane':return registry(argv)
                    path=Path(argv[argv.index('--dir')+1])/'release-provenance.json';path.write_bytes(pub_path.read_bytes());return b''
                fetched=current/'fetched'
                build.fetch_reference(build.encode(reference),context['version'],fetched,
                    api=lambda path:store.api('/'+path),run=download,producer_only=True,resolver=store.reader)
                bound=build.load(fetched/'offline-source-bindings.json')
                self.assertEqual(bound['online_gate_ref'],producer['online_gates'])
                self.assertEqual(build.load(fetched/'offline-producer-inputs.json')['online_gates'],producer['online_gates'])
                request=c_fixture.ContractTests().request();request.update(mode='production',intent=inputs['intent'],
                    online_manifest=inputs['online_manifest'],lock=inputs['lock'],online_gates=inputs['online_gates'],platform=inputs['platform'])
                view=normal_release_adapter.normal_release_v2(pub_path.read_bytes(),request,store.reader.read)
                self.assertEqual(view['native_part_count'],16);self.assertEqual(view['registry_ref_count'],15)
                outputs.append(bound)
            self.assertNotEqual(outputs[0]['online_gate_ref'],outputs[1]['online_gate_ref'])
            self.assertNotEqual(outputs[0]['online_manifest_sha256'],outputs[1]['online_manifest_sha256'])


if __name__=='__main__':unittest.main()
