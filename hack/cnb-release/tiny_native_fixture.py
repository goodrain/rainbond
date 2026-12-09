"""Isolated Linux AMD64 primitive fixture; never a real delivery acceptance."""
import argparse,hashlib,io,json,re,shutil,tarfile,tempfile,threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import parse_qs,urlsplit,quote
from urllib.request import Request,urlopen
import offline_set,platform_oci_cache,server_archive
import server_offline_continuation_test as transaction
import offline_consumer,offline_inputs
from server_offline_continuation import OfflineSet


def sha(body):return hashlib.sha256(body).hexdigest()
def write(path,value):
    body=value if isinstance(value,bytes)else offline_set.canonical(value)+b'\n';path.write_bytes(body)
    return {'path':str(path),'sha256':sha(body)}


def run(binaries,root):
    fixture=transaction.OfflineTransactionTests();home,owned,cache,graph,missing,runtime_sha,runtime,job,builder=fixture.fixture(root)
    objects={};cnb=json.loads(offline_set.read_fixed(job['cnb']))
    job['bootstrap_limit']=128*1024**2
    for package in cnb['packages']:
        body=('tiny verified CNB fixture '+package['kind']+package['architecture']).encode();package['sha256']=sha(body);package['size']=len(body)
        package['url']='https://buildpack.rainbond.com/cnb/releases/'+cnb['snapshot']+'/packages/'+sha(body)+'/'+package['name'];objects[package['url']]=body
    job['cnb']=write(root/'actual-cnb.json',cnb);job['continuation']['descriptor_base']['fixture_only']=True
    pub=json.loads(offline_set.read_fixed(job['published']));records={**pub['images'],**pub['baseline_images']}
    chart_io=io.BytesIO()
    with tarfile.open(fileobj=chart_io,mode='w:gz')as archive:
        chart={'rainbond/Chart.yaml':b'apiVersion: v2\nname: rainbond\nversion: 1.0.0\nappVersion: fixture\ndescription: Isolated native primitive fixture\n',
            'rainbond/templates/deployment.yaml':('apiVersion: apps/v1\nkind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n'+''.join('      - name: fixture-'+str(i)+'\n        image: '+r['image']+'\n        imagePullPolicy: Never\n'for i,r in enumerate(list(records.values())[:12]))).encode()}
        for name,body in chart.items():
            member=tarfile.TarInfo(name);member.size=len(body);member.mode=0o644;archive.addfile(member,io.BytesIO(body))
    chart_body=chart_io.getvalue()
    for arch,spec in job['architectures'].items():
        for row in spec['local_assets']:
            if row['name']in('roi','verify-cnb','render-check')and arch=='amd64':
                path=Path(binaries)/row['name'];row.update(path=str(path),sha256=offline_set.sha(path))
            elif row['name']=='offline-packages/rainbond.tgz':
                path=root/(arch+'-chart.tgz');path.write_bytes(chart_body);row.update(path=str(path),sha256=sha(chart_body))
        proof=json.loads(offline_set.read_fixed(spec['sdk_proof']));proof['cnb_manifest_sha256']=job['cnb']['sha256']
        proof['native_verifier_sha256']=next(r['sha256']for r in spec['local_assets']if r['name']=='verify-cnb')
        for row in proof['assets']:
            name=row['name'].split('/',1)[1];body=('tiny original raw fixture '+name).encode();objects[row['url']]=body
            row.update(sha256=sha(body),bytes=len(body))
            for package in proof['sdk_plan']:
                if package['Name']==name:package['SHA256']=sha(body)
        item=write(root/(arch+'-sdk.json'),proof);spec['sdk_proof']=item
        spec['sdk_remote_assets']=[{**{k:v for k,v in row.items()if k!='upstream_uri'},'source_proof_sha256':item['sha256']}for row in proof['assets']]
    metadata=root/'actual-metadata'
    def fetch(kind,ref,limit):return (graph['manifests']if kind=='manifest'else graph['configs'])[ref.rsplit('@',1)[1]]
    platform_oci_cache.fetch_metadata(job['published'],job['cnb'],metadata,fetch);job['platform_metadata']=str(metadata)
    (cache/'blobs/sha256'/missing[7:]).write_bytes(graph['blobs'][missing]);(cache/'blobs/sha256'/runtime_sha).write_bytes(runtime)
    calls=[];tx=None
    def publisher(kind,arch,path,proof):
        document=tx.metadata_catalog_bytes if kind=='metadata'else tx.document_bytes
        binding={'document_sha256':sha(document),'cnb_manifest_sha256':tx.cnb['sha256'],'platform_provenance_sha256':tx.published['sha256'],
            'snapshot':cnb['snapshot'],'platform_tag':tx.tag};selector={'kind':kind}
        if kind=='bootstrap':selector['architecture']=arch
        if kind=='metadata':selector['name']=arch
        import offline_storage
        body=path.read_bytes();target=offline_storage.select_subject(document,offline_set.read_fixed(tx.cnb),offline_set.read_fixed(tx.published),binding,selector,source_sha256=sha(body),source_size=len(body))
        objects[target['url']]=body;calls.append({'kind':kind,'architecture':arch,'bytes':len(body),'sha256':sha(body)})
        return {'sha256':sha(body),'size':len(body),'url':target['url'],'authenticated_whole_object_verified':True,'public_whole_object_verified':True}
    with server_archive.pack_lock(owned):
        tx=OfflineSet(job,home=home,publisher=publisher,bootstrap_builder=builder);plan=tx.plan();tx.preflight({'schema_version':1,'files':[]})
        packed=tx.complete();tx.close()
    requests=[]
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            uri=parse_qs(urlsplit(self.path).query).get('url',[''])[0];body=objects.get(uri)
            if body is None:self.send_error(404);return
            etag='"'+sha(body)+'"'
            if self.headers.get('If-Match')not in(None,etag):self.send_error(412);return
            start=0;end=len(body)-1;status=200;value=self.headers.get('Range')
            if value:
                match=re.fullmatch('bytes=([0-9]+)-([0-9]+)',value)
                if match is None:self.send_error(416);return
                start=int(match[1]);end=min(int(match[2]),end);status=206
            data=body[start:end+1];self.send_response(status);self.send_header('Content-Length',str(len(data)));self.send_header('ETag',etag)
            if status==206:self.send_header('Content-Range','bytes %d-%d/%d'%(start,end,len(body)))
            self.end_headers();self.wfile.write(data);requests.append({'status':status,'bytes':len(data)})
        def log_message(self,*args):pass
    http=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=http.serve_forever,daemon=True);thread.start()
    def lowlevel(request,timeout=60):
        uri=request.full_url if hasattr(request,'full_url')else request
        headers=dict(request.header_items())if hasattr(request,'header_items')else{}
        return urlopen(Request('http://127.0.0.1:'+str(http.server_port)+'/?url='+quote(uri,safe=''),headers=headers),timeout=timeout)
    def public(uri,limit):
        with lowlevel(Request(uri))as response:return response.read(limit+1)
    try:
        ref={'kind':'https',**{k:packed['metadata']['offline-continuation.json'][k]for k in('url','sha256','size')}}
        resolver=offline_inputs.Resolver(root/'native-metadata',{},public=public)
        receipt=offline_consumer.consume(ref,'amd64',root/'consumed',resolver=resolver,range_opener=lowlevel)
    finally:http.shutdown();http.server_close();thread.join(timeout=5)
    assert receipt['fixture_only']is True and receipt['platform19_graph_verified']is True and receipt['original_roi_binary_help_executed']is True
    return {'schema_version':1,'kind':'C-native-small-primitive-result','fixture_only':True,'ready':False,'architecture':'amd64',
        'real_roi_binary_executed':True,'real_original_roi_full_cnb_verifier':True,'actual_helm_render':receipt['actual_helm_render'],
        'platform19_graph_verified':True,'local_http_requests':len(requests),'local_http_body_bytes':sum(r['bytes']for r in requests),
        'range206_requests':sum(r['status']==206 for r in requests),'fixture_publications':calls,'external_publication_injected':True,
        'tos_config_read':False,'github_writes':False,'large_archive_transfer':False,'real_delivery_acceptance':False}


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--binaries',required=True);p.add_argument('--output',required=True);a=p.parse_args()
    root=Path(tempfile.mkdtemp(prefix='cnb-native-small-fixture-'));result=run(a.binaries,root)
    Path(a.output).write_bytes(offline_set.canonical(result)+b'\n');print(json.dumps(result,sort_keys=True))
