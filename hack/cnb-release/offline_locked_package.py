"""Run only a restored original package preparer with C's pinned B handoff."""
import argparse,hashlib,importlib.util,json,sys
from pathlib import Path
from types import SimpleNamespace


def main():
    p=argparse.ArgumentParser();p.add_argument('--original-root',required=True);p.add_argument('--extension-root',required=True)
    p.add_argument('--arguments',required=True);p.add_argument('--action',required=True);p.add_argument('--pins',required=True);a=p.parse_args()
    original=Path(a.original_root);extension=Path(a.extension_root);sys.path.insert(0,str(original))
    import relay,release
    # The package preparer and its own allowlist remain the original bytes.
    # Added transport modules are separately bound by C's extension manifest.
    pins=json.loads(Path(a.pins).read_bytes())
    for name in('artifact_receive','artifact_handoff','artifact_upload'):
        file=extension/(name+'.py');raw=file.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=pins[name+'.py']:raise ValueError('C extension transport source differs')
        spec=importlib.util.spec_from_file_location(name,file);module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    import artifact_handoff,artifact_upload,os
    args=SimpleNamespace(**json.loads(Path(a.arguments).read_bytes()));environment=dict(os.environ)
    def handoff(**values):
        return artifact_handoff.transfer(**values,source_root=extension,pins={n+'.py':pins[n+'.py']for n in artifact_handoff.MODULES},
            upload=lambda name,stage:artifact_upload.action_upload(name,stage,environment,a.action))
    relay.package(args,environment,handoff=handoff)


if __name__=='__main__':main()
