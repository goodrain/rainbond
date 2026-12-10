"""Explicit candidate association for identical five-role archive bytes.

This preserves all original evidence and never creates a re-bound image part,
Ready flag, security acceptance, or successful GHA producer claim.
"""
import argparse
import hashlib
import json
from pathlib import Path

import inventory
import oci_archive
import server_oci

FILES=('source-input-manifest.json','source-publication-manifest.json','source-image-part.json',
       'source-archive.json','source-publication.json','source-invocation.json',
       'source-registry-producer.json','source-runtime.json','source-state.json')
DEFAULT_METADATA_FIELDS=('sources','worker_sha256','smoke_architectures','buildkit_smoke','acceptance','provenance','source_provenance','online_candidate')
PROTECTED={'images','image_architectures','snapshot','release','dependency_mirror'}
# Audited original helper for historical distinct-role archives only. Its source
# identity remains in the original evidence; the current verifier rechecks the graph.
LEGACY_HELPER_SHA='e3cd0f3a3ae1056d049c187df91badc6c3b79a97557acc140f0ee6760a795ab6'


def require(ok,message):
    if not ok:raise ValueError(message)


def sha(raw):return hashlib.sha256(raw).hexdigest()


def associate(current_manifest_bytes,source_dir,*,allowed_metadata_fields=DEFAULT_METADATA_FIELDS):
    current=json.loads(current_manifest_bytes);inventory.validate_manifest(current)
    root=server_oci.unlinked(source_dir)
    require(isinstance(allowed_metadata_fields,(list,tuple))and all(isinstance(x,str)for x in allowed_metadata_fields)
            and not PROTECTED.intersection(allowed_metadata_fields),'graph or namespace fields cannot be metadata allowances')
    raw={};values={};evidence={}
    for name in FILES:
        p=server_oci.regular(root/name);require(p.stat().st_size<=4*1024**2,'bounded source evidence required')
        raw[name]=p.read_bytes();values[name]=json.loads(raw[name]);evidence[name]={'sha256':sha(raw[name]),'bytes':len(raw[name])}
    original=values['source-input-manifest.json'];published=values['source-publication-manifest.json']
    part=values['source-image-part.json'];archive=values['source-archive.json'];receipt=values['source-publication.json']
    invocation=values['source-invocation.json'];runtime=values['source-runtime.json'];state=values['source-state.json']
    inventory.validate_manifest(original);inventory.validate_manifest(published)
    for key in PROTECTED:require(current.get(key)==original.get(key)==published.get(key),'archive graph, import references or namespace changed: '+key)
    changed=sorted(k for k in set(original)|set(current)if original.get(k)!=current.get(k))
    require(set(changed)<=set(allowed_metadata_fields),'changed fields need explicit metadata-only review')
    require(part.get('base_manifest_sha256')==sha(raw['source-input-manifest.json'])and part.get('artifacts')==[],'original image part binding differs')
    package=part['package'];expected={'name':'cnb-images-all.tar.gz','architecture':'all','kind':'images',
        'sha256':archive['sha256'],'size':archive['bytes'],'url':package['url']}
    require(package==expected and published.get('packages')==[package],'original package bytes or publication manifest differs')
    public=original['dependency_mirror'][:-len('/dependencies')]
    require(package['url']==public+'/packages/'+package['sha256']+'/'+package['name'],'original immutable archive URL differs')
    oci_archive.validate_image_inventory(current['images'],current['image_architectures'])
    allowed_helpers={server_oci.HELPER_SHA}
    if not oci_archive.shared_php_pair(current['images']):allowed_helpers.add(LEGACY_HELPER_SHA)
    source_helper=archive.get('archive_helper_sha256')
    require(isinstance(source_helper,str)and source_helper in allowed_helpers,'original archive helper is not audited for this image inventory')
    require(archive.get('complete')is True and archive.get('image_execution')is False
            and archive.get('images')==current['images']and archive.get('image_architectures')==current['image_architectures'],
            'original full fixed graph archive record required')
    require(receipt.get('ok')is True and receipt.get('authenticated_whole_object_verified')is True and receipt.get('public_whole_object_verified')is True
            and receipt.get('subject')=={'kind':'images','architecture':'all'}and receipt.get('sha256')==package['sha256']
            and receipt.get('size')==package['size']and receipt.get('url')==package['url'],'original complete dual readback evidence required')
    require(receipt['binding']['manifest_sha256']==sha(raw['source-publication-manifest.json'])
            and receipt['binding']['snapshot']==current['snapshot']and receipt['binding']['release']==current['release'],'original upload binding differs')
    require(invocation.get('complete')is True and invocation.get('package')==package and invocation.get('publication')==receipt
            and invocation.get('ready')is False and invocation.get('gha_producer_success')is False,'original candidate invocation must remain independently reported')
    require(runtime.get('files',{}).get('server_fixed_archive.py')==source_helper,'original runtime helper fingerprint differs')
    require(state.get('manifest_sha256')==sha(raw['source-input-manifest.json'])and state['inventory']['images']==current['images']
            and state['inventory']['image_architectures']==current['image_architectures'],'original graph inventory binding differs')
    metadata=root/'metadata'
    for row in state['request']['metadata']:
        require(row['path']in('index.json','oci-layout')or __import__('re').fullmatch(r'blobs/sha256/[0-9a-f]{64}',row['path']),'invalid metadata evidence path')
        p=server_oci.regular(metadata/row['path']);body=p.read_bytes()
        require(len(body)==row['size']and sha(body)==row['sha256'],'original metadata bytes differ')
        evidence['metadata/'+row['path']]={'sha256':sha(body),'bytes':len(body)}
    graph=server_oci.plan(metadata,current['images'],current['image_architectures'],root/'.not-a-cas')
    require(graph['required']==state['inventory']['required']and len(graph['required'])==archive['required_blob_count']
            and sum(graph['required'].values())==archive['required_blob_bytes'],'original complete graph differs')
    identity={'images':current['images'],'image_architectures':current['image_architectures'],'required':graph['required']}
    return {'schema_version':1,'purpose':'explicit_identical_image_graph_candidate_reuse','scope':'image_archive_bytes_only',
            'current_manifest_sha256':sha(current_manifest_bytes),'source_manifest_sha256':sha(raw['source-input-manifest.json']),
            'source_publication_manifest_sha256':sha(raw['source-publication-manifest.json']),
            'graph_identity_sha256':sha(server_oci.canonical(identity)),'changed_fields':changed,
            'allowed_metadata_fields':list(allowed_metadata_fields),'archive':package,'source_evidence':evidence,
            'source_invocation':invocation.get('invocation'),'source_registry_producer':values['source-registry-producer.json'],
            'candidate_only':True,'security_accepted':False,'ready':False,'gha_production_proof':False,
            'fresh_object_readback_performed':False,'original_receipts_preserved':True}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for key in('current-manifest','current-sha256','source-dir','output'):parser.add_argument('--'+key,required=True)
    parser.add_argument('--allow-metadata-field',action='append',default=[])
    args=parser.parse_args();current=server_oci.regular(args.current_manifest).read_bytes()
    require(sha(current)==args.current_sha256,'current manifest exact SHA256 differs')
    result=associate(current,args.source_dir,allowed_metadata_fields=tuple(DEFAULT_METADATA_FIELDS)+tuple(args.allow_metadata_field))
    output=server_oci.unlinked(args.output);require(not output.exists(),'fresh association output required')
    with output.open('xb')as stream:stream.write(server_oci.canonical(result)+b'\n')

if __name__=='__main__':main()
