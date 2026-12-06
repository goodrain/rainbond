"""Publish only verified Ready metadata through the common server lease."""
import hashlib,json
import buildkit_proof
import inventory
import namespace
import server_archive
import server_driver
import phase_log


class Metadata:
    def __init__(self,raw,context,*,home=None,storage_upload=None,log=None):
        self.raw=raw;self.manifest=json.loads(raw);inventory.validate_manifest(self.manifest,require_complete=True)
        namespace.require(self.manifest.get('smoke_architectures')==['amd64','arm64'])
        buildkit_proof.verify_ready(self.manifest)
        namespace.require(len(self.manifest.get('packages',[]))==3)
        self.context=namespace.context(context);namespace.require(context['release']==self.manifest['release']and context['snapshot']==self.manifest['snapshot']);self.root,self.cache,task=namespace.paths(context,home)
        self.scope=namespace.directory(task/'ready-metadata',self.root)
        self.upload=storage_upload;self.log=log or phase_log.Log('all',context['attempt'],runner='server')
    def plan(self):return {'schema_version':1,'purpose':'ready_metadata','manifest_sha256':hashlib.sha256(self.raw).hexdigest(),'ready':False}
    def complete(self,profile):
        server_archive._held_lock(self.root)
        helper=server_driver.Dependencies.__new__(server_driver.Dependencies);helper.manifest=self.manifest;helper.log=self.log
        if self.upload is None:
            import remote_storage;helper.upload=remote_storage.upload
        else:helper.upload=self.upload
        results=[]
        for name,body in(('cnb-release.json',self.raw),('cnb-release.json.sha256',(hashlib.sha256(self.raw).hexdigest()+'  cnb-release.json\n').encode())):
            path=namespace.unlinked(self.scope/name)
            if path.exists():namespace.require(path.read_bytes()==body)
            else:path.write_bytes(body)
            path.chmod(0o400)
            with self.log.phase('ready_metadata',bytes=len(body)):results.append(helper._publish(path,{'kind':'metadata','name':name},self.manifest,profile,manifest_bytes=self.raw))
        return {'schema_version':1,'manifest_sha256':hashlib.sha256(self.raw).hexdigest(),'metadata':results,'whole_object_verified':True}
    def close(self):pass
