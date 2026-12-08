"""Read the final native ACL closure using the reviewed v2 parser. Never installs."""
from pathlib import Path
import hashlib
import json
import os
import sys

sys.path.insert(0,'/proof')
import install_fixed as reviewed
from elf_identity import identity as static_elf

sha=lambda path:hashlib.sha256(Path(path).read_bytes()).hexdigest()
policy_path=Path('/proof/runtime-policy.json')
assert sha(policy_path)==reviewed.POLICY_SHA
policy=json.loads(policy_path.read_text());arch=os.environ['ARCHITECTURE'];rules=policy['architectures'][arch]
receipt_path=Path(reviewed.RECEIPT_PATH);receipt=json.loads(receipt_path.read_text())
assert receipt['architecture']==arch and receipt['runtime_policy_sha256']==sha(policy_path)
states={path:reviewed.state(Path(path))for path in rules['files']}
assert states==receipt['after_files']
assert {p:reviewed.attributes(Path(p))for p in rules['files']}==receipt['original_attributes_unchanged']
assert reviewed.metadata(policy,arch)==receipt['package_metadata_unchanged']
aliases={name:str(Path(name).resolve())for name in receipt['aliases']}
assert aliases==receipt['aliases']and all(Path(name).is_file()for name in aliases)
links={}
for name,expected in receipt['alias_link_metadata'].items():
    path=Path(name);observed=path.lstat()
    links[name]={'target':os.readlink(path),'mode':observed.st_mode&0o7777,'uid':observed.st_uid,'gid':observed.st_gid}
assert links==receipt['alias_link_metadata']
selected_symbols={path:static_elf(Path(path).read_bytes(),symbols=True)for path in rules['files']}
output=Path(sys.argv[1]);assert output.parent.is_dir()and not output.exists()
value={'schema':1,'architecture':arch,'installation_receipt_sha256':sha(receipt_path),
       'runtime_policy_sha256':sha(policy_path),'collector_source_sha256':sha(__file__),
       'parser_sources':{name:sha(Path('/proof')/name)for name in ['install_fixed.py','elf_identity.py']},
       'aliases':aliases,'alias_link_metadata':links,
       'actual_provider_and_consumer_symbols':selected_symbols,
       'actual_files':states,'actual_consumer_paths':rules['consumer_paths'],'provider':rules['library_path'],
       'attributes':{p:reviewed.attributes(Path(p))for p in rules['files']},
       'full_rootfs_traversal':'separate stopped-export data collector required',
       'application_or_ACL_candidate_executed_by_collector':False,'trusted_package_metadata_utility_invoked':'dpkg-query','CVE_disposition':None}
output.write_text(json.dumps(value,sort_keys=True,indent=2)+'\n')
