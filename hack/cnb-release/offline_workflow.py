#!/usr/bin/env python3
"""Workflow CLI for immutable offline phases. No resolve, image build or Release write."""
import argparse,hashlib,json,os,re,sys
from pathlib import Path
import continuation_contract as contract
import offline_pipeline as pipeline
import offline_inputs,offline_wire,offline_transport,artifact_handoff,artifact_upload

HERE=Path(__file__).resolve().parent


def online_validator(value,*,raw_lock=None):
    import online,inventory,buildkit_proof
    legacy=lambda current:online.verify(current,inventory,buildkit_proof)
    return offline_inputs.bind_online_validator(raw_lock,legacy)(value)


def output(name,value):
    path=os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path,'a')as stream:stream.write(name+'='+str(value)+'\n')


def artifact_ref(file,name,artifact_id,environment):
    path=Path(file);body=path.read_bytes()
    value={'kind':'github_artifact','repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
        'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'artifact_id':int(artifact_id),'name':name,'file':path.name,
        'sha256':hashlib.sha256(body).hexdigest(),'size':len(body)}
    contract.validate_ref(value);return value


def manifest(root):
    names={n+'.py'for n in offline_transport.MODULES}|{'offline_pipeline.py','offline_workflow.py','offline_consumer.py','offline_reuse.py',
        'offline_inputs.py','offline_wire.py','offline_port.py','offline_locked_source.py','offline_locked_package.py','offline_asset_prepare.py','offline_server_client.py','make_test_chart.py','verify_offline_set.py','verify_cnb.go','render_chart.go',
        'test-install.sh','cluster.yaml.example','README-test.txt','free-space.sh'}
    names|=offline_inputs.online_verifier_files()
    b_names={'namespace.py','ssh_auth.py','ssh_receiver.py','ssh_chunks.py','ssh_transfer.py','artifact_handoff.py','artifact_receive.py','artifact_upload.py','relay_transport.py','relay.py'}
    sha=lambda name:hashlib.sha256((Path(root)/name).read_bytes()).hexdigest()
    return {'schema_version':1,'kind':'rainbond-offline-runtime-kit','modules':{n:sha(n)for n in sorted(names)},
        'b_modules':{n:sha(n)for n in sorted(b_names)},'image_reuse_evidence':None}


def parser():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('command',choices=('validate','prepare-assets','package-missing','pack','finalize','artifact-ref','emit','install-action','runtime-manifest','field'))
    for name in('request','request-sha256','root','output','action-upload','file','name','artifact-id','amd64-ref','arm64-ref','field'):
        p.add_argument('--'+name)
    p.add_argument('--code-root',default=str(HERE));p.add_argument('--parent-wait-seconds',type=int,default=1800)
    return p


def main():
    p=parser();a=p.parse_args();environment=dict(os.environ)
    try:
        if a.command=='validate':
            raw=offline_wire.decode_bytes(a.request if a.request is not None else environment['OFFLINE_REQUEST_JSON'])
            expected=offline_wire.decode_sha(a.request_sha256 if a.request_sha256 is not None else environment['OFFLINE_REQUEST_SHA256'])
            value=pipeline.validate(raw,expected,a.root,a.code_root,online_validator,environment)
            execute=environment.get('OFFLINE_EXECUTE_REQUESTED')=='true'and json.loads(raw)['execution']=='execute_test'
            output('execute','true'if execute else'false')
            bundle=pipeline.Bundle(a.root);state=bundle.load()
            online_doc=json.loads(bundle.read(state['originals']['online_manifest']))
            if isinstance(online_doc.get('images'),dict)and'builder'in online_doc['images']and'run'in online_doc['images']:
                output('cnb_manifest_sha256',state['originals']['online_manifest']['sha256'])
                output('cnb_expected_builder',online_doc['images']['builder'])
                output('cnb_expected_run',online_doc['images']['run'])
        elif a.command=='prepare-assets':value=pipeline.prepare_assets(a.root,a.code_root,environment)
        elif a.command=='package-missing':value=pipeline.package_missing(a.root,a.code_root,environment,a.action_upload)
        elif a.command=='pack':
            value=pipeline.pack(a.root,a.code_root,environment,a.action_upload)
            output('offline_cnb_ref',offline_wire.encode_ref(pipeline.metadata_ref(value['metadata']['cnb-offline.json'])))
            output('offline_descriptor_ref',offline_wire.encode_ref(pipeline.metadata_ref(value['metadata']['offline-continuation.json'])))
        elif a.command=='finalize':
            refs={'amd64':offline_wire.decode_ref(a.amd64_ref),'arm64':offline_wire.decode_ref(a.arm64_ref)}
            value,publication=pipeline.finalize(a.root,a.code_root,environment,a.action_upload,refs,online_validator,parent_wait_seconds=a.parent_wait_seconds)
            output('result_ref',offline_wire.encode_ref(pipeline.metadata_ref(publication['metadata']['continuation-result.json'])))
            output('native_receipts_ref',offline_wire.encode_ref(pipeline.metadata_ref(publication['metadata']['native-acceptance.json'])))
            output('ready','true');output('state','verified')
        elif a.command=='artifact-ref':
            value=artifact_ref(a.file,a.name,a.artifact_id,environment);output(a.field or'ref',offline_wire.encode_ref(value))
        elif a.command=='emit':
            state=pipeline.Bundle(a.root).load();value=state.get('final_result',state.get('server_result',{}))
            output('ready','true'if state.get('state')=='verified'else'false');output('state',state.get('state','planned'))
        elif a.command=='field':
            bundle=pipeline.Bundle(a.root);state=bundle.load()
            online_doc=json.loads(bundle.read(state['originals']['online_manifest']))
            images=online_doc.get('images')if isinstance(online_doc,dict)else{}
            allowed={'go_version':state['tools']['go_version'],'roi_repository':state['tools']['roi_repository'],
                'roi_source_commit':state['request']['roi_assets']['roi_source_commit'],
                'cnb_manifest_sha256':state['originals']['online_manifest']['sha256'],
                'cnb_expected_builder':images.get('builder','')if isinstance(images,dict)else'',
                'cnb_expected_run':images.get('run','')if isinstance(images,dict)else''}
            contract.require(a.field in allowed and bool(allowed[a.field]));value=allowed[a.field];output(a.field,value)
        elif a.command=='runtime-manifest':value=manifest(a.code_root)
        else:
            target=Path(a.output);contract.require(not target.exists())
            value={'url':'https://raw.githubusercontent.com/actions/upload-artifact/'+artifact_upload.ACTION_REVISION+'/dist/upload/index.js',
                'sha256':artifact_upload.ACTION_SHA256}
            import inventory
            from urllib.request import Request
            with inventory._safe_open(Request(value['url']),timeout=120)as response:body=response.read(8*1024**2+1)
            contract.require(len(body)<=8*1024**2 and hashlib.sha256(body).hexdigest()==value['sha256']);target.write_bytes(body)
            return 0
        if a.output:
            Path(a.output).write_bytes(json.dumps(value,sort_keys=True,separators=(',',':')).encode()+b'\n')
        return 0
    except contract.ProducerAttemptMismatch as error:
        print(json.dumps(error.record(),sort_keys=True));return 2
    except BaseException:
        # External client/API text and opaque credentials never become workflow logs.
        print(json.dumps({'stage':'offline_continuation_failed','phase':a.command,'ready':False,'exit_code':2},sort_keys=True));return 2


if __name__=='__main__':raise SystemExit(main())
