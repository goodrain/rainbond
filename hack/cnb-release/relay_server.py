#!/usr/bin/env python3
"""A single SSH stdio transaction owns the COMMON server lease until completion."""
import base64,hashlib,json,os,sys,tempfile,re,shutil
from pathlib import Path

import client_config
import namespace
import remote_storage
import phase_log
import previous_ready
import server_archive
import server_driver
import server_images
import server_metadata

MAX_FRAME=4*1024**2


def require(ok):
    if not ok:raise ValueError('bounded server relay request rejected')


def read(stream):
    raw=stream.readline(MAX_FRAME+1)
    if not raw:return None
    require(len(raw)<=MAX_FRAME and raw.endswith(b'\n'))
    value=json.loads(raw);require(isinstance(value,dict));return value


def emit(stream,value):
    raw=namespace.canonical(value)+b'\n';require(len(raw)<=MAX_FRAME)
    stream.write(raw);stream.flush()


def serve(initial,input_stream,output_stream,*,home=None,opener=None,storage_upload=None):
    phase='input';transaction=None
    try:
        require(set(initial)=={'context','manifest_sha256','kind','architecture','mirrors','tos_prefix','client_sha256','verified_memfd_client_sha256','previous_manifest_sha256','previous_lock_sha256','image_metadata','crane_sha256','blob_sources'})
        require(all(isinstance(initial[key],str)and re.fullmatch('[0-9a-f]{64}',initial[key])for key in('manifest_sha256','client_sha256','verified_memfd_client_sha256')))
        context=namespace.context(initial['context']);root,cache,task=namespace.paths(context,home)
        manifest_path=namespace.regular(cache/'blobs/sha256'/initial['manifest_sha256'],4*1024**2)
        require(namespace.sha(manifest_path)==initial['manifest_sha256'])
        raw=manifest_path.read_bytes();require(initial['kind']in('resources','dependencies','images','metadata'))
        def timing_event(value):
            sys.stderr.write(json.dumps(value,sort_keys=True)+'\n');sys.stderr.flush()
        log=phase_log.Log(initial['architecture'],context['attempt'],emit=timing_event,runner='server')
        previous=None
        if initial['previous_manifest_sha256'] is not None:
            require(all(isinstance(initial[key],str)and re.fullmatch('[0-9a-f]{64}',initial[key])for key in('previous_manifest_sha256','previous_lock_sha256')))
            prior_raw=namespace.regular(cache/'blobs/sha256'/initial['previous_manifest_sha256'],4*1024**2).read_bytes()
            prior_lock=namespace.regular(cache/'blobs/sha256'/initial['previous_lock_sha256'],4*1024**2).read_bytes()
            require(hashlib.sha256(prior_raw).hexdigest()==initial['previous_manifest_sha256']and hashlib.sha256(prior_lock).hexdigest()==initial['previous_lock_sha256'])
            previous=previous_ready.validate(prior_raw,prior_lock)
            if previous['dependency_mirror']not in initial['mirrors']:initial['mirrors'].append(previous['dependency_mirror'])
        if initial['kind']in('dependencies','resources'):
            require(initial['architecture']in('amd64','arm64'))
            factory=server_driver.Resources if initial['kind']=='resources' else server_driver.Dependencies
            transaction=factory(raw,initial['architecture'],context,home=home,mirrors=initial['mirrors'],opener=opener,storage_upload=storage_upload,log=log,previous_source=previous)
        elif initial['kind']=='images':
            require(initial['architecture']=='all')
            transaction=server_images.Images(raw,context,initial['image_metadata'],home=home,previous=previous,opener=opener,storage_upload=storage_upload,log=log,blob_sources=initial['blob_sources'])
        else:
            require(initial['architecture']=='all')
            transaction=server_metadata.Metadata(raw,context,home=home,storage_upload=storage_upload,log=log)
        def verify_client(profile):
            if initial['kind']in('dependencies','resources')and any(row['disposition']=='reuse'for row in transaction.plan_value['resources']):
                return client_config.verify_readonly(profile,transaction.manifest,transaction.plan_value)
            if initial['kind']=='metadata':
                source=transaction.manifest;packages=source['packages'];mirror=source['dependency_mirror']
            else:
                require(previous is not None);source=previous['manifest'];packages=previous['packages'];mirror=previous['dependency_mirror']
            ending='/releases/'+source['snapshot']+'/dependencies'
            public=mirror[:-len(ending)]if mirror.endswith(ending)else mirror
            anchor=next(row['url']for row in packages if row['kind']=='images'and row['architecture']=='all')
            return client_config.verify_anchor(profile,public,anchor)
        # The path is COMMON across releases, runs, architectures and ROI callers.
        # Incoming receiver workers must present this session's reservation while
        # this same process holds the kernel flock below.
        phase='lease'
        with server_archive.pack_lock(root,timeout_seconds=3600):
            emit(output_stream,{'type':'ready','context':context,'kind':initial['kind'],'architecture':initial['architecture']})
            while True:
                request=read(input_stream)
                if request is None:break
                operation=request.get('operation');phase=operation if operation in('client-info','crane-info','reserve-client','reserve-crane','client-gate','plan','reserve','complete','quit')else'input'
                if request=={'operation':'client-info'}:
                    result=client_config.stage_existing_client(initial['client_sha256'],home=home)
                elif request=={'operation':'crane-info'}:
                    require(isinstance(initial['crane_sha256'],str)and re.fullmatch('[0-9a-f]{64}',initial['crane_sha256']))
                    result=client_config.stage_existing_client(initial['crane_sha256'],home=home,name='crane')
                    if result['elf_amd64']is True:transaction.crane=root/'tools'/initial['crane_sha256']/'crane'
                elif operation in('reserve-client','reserve-crane'):
                    require(set(request)=={'operation','bytes'}and type(request['bytes'])is int and 64<=request['bytes']<=256*1024**2)
                    pin=initial['client_sha256']if operation=='reserve-client'else initial['crane_sha256'];require(isinstance(pin,str)and re.fullmatch('[0-9a-f]{64}',pin))
                    size=request['bytes'];name='tosutil'if operation=='reserve-client'else'crane'
                    budget=client_config.tool_transfer_budget(name,size,shutil.disk_usage(root).free)
                    token=hashlib.sha256(namespace.canonical({'context':context,'tool':name,'sha256':pin,'bytes':size,'manifest_sha256':initial['manifest_sha256']})).hexdigest()
                    marker={'schema_version':1,'reservation_id':token,'owner_pid':os.getpid(),'context':context,'files':{pin:size},
                        'manifest_sha256':initial['manifest_sha256'],'incoming_bytes':size,'reserve_bytes':1024**3}
                    namespace.reserve_marker(root,marker)
                    result={**budget,'reservation_id':token,'files':marker['files']}
                    client_config.validate_tool_budget(result,name,pin,size)
                elif request=={'operation':'plan'}:
                    result=transaction.plan(known_artifacts=previous['artifacts']if previous else None)if initial['kind']in('dependencies','resources')else transaction.plan()
                elif operation=='reserve':
                    require(set(request)=={'operation','receipt'})
                    result=transaction.preflight(request['receipt'])
                elif operation=='client-gate':
                    require(set(request)=={'operation','tos_config_b64','tos_config_sha256'})
                    original=bytearray(base64.b64decode(request['tos_config_b64'],validate=True));rebased=None
                    try:
                        require(0<len(original)<=65536 and hashlib.sha256(original).hexdigest()==request['tos_config_sha256'])
                        with tempfile.TemporaryDirectory(prefix='.read-client-',dir=transaction.scope)as temporary:
                            os.chmod(temporary,0o700);rebased=client_config.rebase_documented_paths(original,Path(temporary));original[:]=b'\x00'*len(original)
                            profile={'schema_version':1,'tos_config_b64':base64.b64encode(rebased).decode(),'tos_config_sha256':hashlib.sha256(rebased).hexdigest(),
                                'client_path':str(root/'tools'/initial['client_sha256']/'tosutil'),'client_sha256':initial['client_sha256'],'tos_prefix':initial['tos_prefix']}
                            result=verify_client(profile)
                            transaction.client_gate=result
                    finally:
                        original[:]=b'\x00'*len(original)
                        if rebased is not None:rebased[:]=b'\x00'*len(rebased)
                elif operation=='complete':
                    require(set(request)=={'operation','tos_config_b64','tos_config_sha256'})
                    original=bytearray(base64.b64decode(request['tos_config_b64'],validate=True));rebased=None
                    try:
                        require(0<len(original)<=65536 and hashlib.sha256(original).hexdigest()==request['tos_config_sha256'])
                        with tempfile.TemporaryDirectory(prefix='.client-',dir=transaction.scope)as temporary:
                            os.chmod(temporary,0o700);rebased=client_config.rebase_documented_paths(original,Path(temporary));original[:]=b'\x00'*len(original)
                            pin=initial['client_sha256'];client=root/'tools'/pin/'tosutil'
                            require(client_config.exact_client(client,pin)is not None)
                            profile={'schema_version':1,'tos_config_b64':base64.b64encode(rebased).decode(),'tos_config_sha256':hashlib.sha256(rebased).hexdigest(),
                                'client_path':str(client),'client_sha256':pin,'verified_memfd_client_sha256':initial['verified_memfd_client_sha256'],'tos_prefix':initial['tos_prefix']}
                            require(getattr(transaction,'client_gate',{}).get('client_sha256')==pin)
                            gate=verify_client(profile)
                            require(gate['memfd_config_read_accepted']is True and gate['stat_succeeded']is True)
                            profile['verified_memfd_client_sha256']=gate['client_sha256']
                            result=transaction.complete(profile)
                    finally:
                        original[:]=b'\x00'*len(original)
                        if rebased is not None:rebased[:]=b'\x00'*len(rebased)
                elif request=={'operation':'quit'}:
                    emit(output_stream,{'type':'result','operation':'quit','value':{'closed':True}});return 0
                else:raise ValueError('fixed relay operation required')
                emit(output_stream,{'type':'result','operation':operation,'value':result})
        return 2
    except BaseException as error:
        value={'type':'error','phase':phase if phase in('input','lease','client-info','crane-info','reserve-client','reserve-crane','client-gate','plan','reserve','complete','quit')else'input'}
        if isinstance(error,remote_storage.Failure):value.update(stage=int(error.stage),code=int(error.code))
        emit(output_stream,value);return 2
    finally:
        if transaction is not None:transaction.close()
