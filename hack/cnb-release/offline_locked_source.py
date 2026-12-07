"""Restore the exact original preparer bytes; never update or re-sign old locks."""
import hashlib,json,shutil
from pathlib import Path
from urllib.request import Request
import continuation_contract as c
import inventory


def restore(lock,gates,code_root,destination,*,opener=None):
    root=Path(destination);root.mkdir(mode=0o700);source=gates['producer']
    c.validate_identity(source);expected=lock.get('preparer_sha256')
    c.require(isinstance(expected,dict)and expected,'original preparer hash map missing')
    origin={}
    for name,digest in expected.items():
        c.relative(name);c.require(c.digest(digest));target=root/name;target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        current=Path(code_root)/name
        if current.is_file()and not current.is_symlink()and hashlib.sha256(current.read_bytes()).hexdigest()==digest:
            body=current.read_bytes();kind='matching-current-byte-copy'
        else:
            url='https://raw.githubusercontent.com/'+source['repository']+'/'+source['source_sha']+'/hack/cnb-release/'+name
            with (opener or inventory._safe_open)(Request(url),timeout=120)as response:body=response.read(c.MAX_META+1)
            kind='original-commit-byte-copy'
        c.require(0<len(body)<=c.MAX_META and hashlib.sha256(body).hexdigest()==digest,'original immutable preparer source unavailable or changed')
        target.write_bytes(body);target.chmod(0o400);origin[name]={'sha256':digest,'source':kind}
    return {'repository':source['repository'],'source_sha':source['source_sha'],'original_lock_rewritten':False,'files':origin}
