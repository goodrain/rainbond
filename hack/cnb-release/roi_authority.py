"""Derive baseline identities from pinned ROI source, SDK plan and real Helm."""
import hashlib,json,re,subprocess,tarfile
from pathlib import Path
import continuation_contract as c
from urllib.request import Request
import inventory as original_inventory

ROLES=c.ROLES
TAG=re.compile(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+:[A-Za-z0-9_][A-Za-z0-9_.-]*(?:@sha256:[a-f0-9]{64})?\Z')
PACKAGER='package-scripts/package-rainbond-images-multiarch.sh'


def sha(raw):return hashlib.sha256(raw).hexdigest()
def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def file_sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb')as stream:
        for chunk in iter(lambda:stream.read(1024**2),b''):h.update(chunk)
    return h.hexdigest()


def fixed(item,limit=4*1024**2):
    c.exact(item,('path','sha256'));p=Path(item['path']).absolute()
    c.require(not any(q.is_symlink()for q in(p,*p.parents))and p.is_file()and p.stat().st_nlink==1
              and p.stat().st_size<=limit and file_sha(p)==item['sha256'],'fixed authority bytes differ')
    return p


def packager_images(raw,release,domain='registry.cn-hangzhou.aliyuncs.com',namespace='goodrain'):
    c.require(isinstance(raw,bytes)and len(raw)<=128*1024 and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+-release',release))
    matches=re.findall(r'^images=\(\s*\n(.*?)^\)',raw.decode(),re.M|re.S)
    c.require(len(matches)==1,'fixed original ROI image array required')
    variables={'IMAGE_DOMAIN':domain,'IMAGE_NAMESPACE':namespace,'VERSION':release};rows={}
    for line in matches[0].splitlines():
        line=line.strip()
        if not line or line.startswith('#'):continue
        c.require(re.fullmatch(r'"[^"\n]+"',line),'unreviewed original ROI image expression')
        value=line[1:-1]
        for key,replacement in variables.items():value=value.replace('${'+key+'}',replacement).replace('$'+key,replacement)
        c.require(TAG.fullmatch(value),'ROI image expression must be a plain fixed reference')
        role=value.split('@')[0].rsplit('/',1)[1].split(':')[0]
        c.require(role not in rows);rows[role]=value
    c.require(rows,'empty original ROI image plan');return rows


def select_baseline(rows,inventory,expected_count=11):
    c.require(inventory.get('schema_version')==1 and inventory.get('kind')=='actual-helm-image-inventory'
              and inventory.get('actual_helm_sdk_render')is True and c.digest(inventory.get('rendered_manifests_sha256'))
              and isinstance(inventory.get('images'),list))
    by_name={}
    for spec in inventory['images']:
        for image in expand_image_spec(spec):
            name=image.split('@')[0].rsplit('/',1)[1].split(':')[0];by_name.setdefault(name,set()).add(image)
    c.require(set(by_name)<=set(rows)|ROLES,'actual fixed charts require an image absent from the original ROI platform plan')
    baseline={}
    for role,reference in rows.items():
        if role in ROLES:continue
        choices=by_name.get(role,set());c.require(len(choices)<=1,'actual chart has conflicting baseline identities')
        baseline[role]={'reference':next(iter(choices))if choices else reference,
                        'authority':'actual-chart'if choices else'original-roi-packager','original_roi_reference':reference}
    c.require(len(baseline)==expected_count,'actual ROI/chart baseline count differs; never pad a test recipe')
    return baseline


def expand_image_spec(value):
    c.require(isinstance(value,str))
    if TAG.fullmatch(value):return [value]
    # Rainbond's existing gateway RbdComponent joins two image tags with @.
    # Preserve that original operator protocol instead of treating it as a pin.
    parts=value.split('@');c.require(len(parts)>1 and all(TAG.fullmatch(p)for p in parts),'actual Helm image expression rejected')
    return parts


def sdk_plans(checker,selection,work,*,runner=subprocess.run):
    executable=fixed(checker,256*1024**2);config=fixed(selection,65536);value=json.loads(config.read_bytes())
    c.exact(value,('schema_version','kind','rke2_version','rainbond_version','cni','nfs_storage_class','mysql'))
    c.require(value['schema_version']==1 and value['kind']=='rainbond-offline-selection-config')
    result={}
    for arch in c.ARCHES:
        done=runner([str(executable),'--sdk-plan',arch,'--selection-config',str(config),'--selection-sha256',selection['sha256']],
                    cwd=str(work),capture_output=True,timeout=60)
        c.require(done.returncode==0 and len(done.stdout)<=c.MAX_META,'original ROI SDK authority failed')
        rows=json.loads(done.stdout);c.require(isinstance(rows,list)and rows)
        names=set()
        for row in rows:
            c.require(isinstance(row,dict)and isinstance(row.get('Name'),str)and row['Name']not in names
                      and isinstance(row.get('URLs'),list)and row['URLs'],'invalid original SDK package plan')
            names.add(row['Name'])
        c.require('rke2.linux-'+arch+'.tar.gz'in names)
        result[arch]=rows
    return result


def helm_inventory(renderer,chart,release,work,*,runner=subprocess.run,output_name='actual-helm-inventory.json'):
    if Path(chart).is_file():
        total=0;names=set()
        with tarfile.open(chart,mode='r|gz')as archive:
            for member in archive:
                name=member.name[2:]if member.name.startswith('./')else member.name
                if member.isdir():continue
                c.relative(name);c.require(member.isreg()and name not in names and 0<=member.size<=c.MAX_META)
                names.add(name);total+=member.size;c.require(len(names)<=4096 and total<=32*1024**2,'chart expansion exceeds bounded metadata')
    c.relative(output_name);output=Path(work)/output_name;c.require(not output.exists())
    done=runner([str(renderer),'--inventory',str(chart),release,str(output)],cwd=str(work),capture_output=True,timeout=120)
    c.require(done.returncode==0 and output.is_file()and output.stat().st_size<=c.MAX_META,'actual Helm inventory failed')
    return json.loads(output.read_bytes())


def capture_chart(package,work):
    c.relative(package['Name']);c.require('/'not in package['Name']and'..'not in package['Name']and package['Name'].endswith('.tgz'))
    for url in package['URLs']:
        c.https(url)
        try:
            with original_inventory._safe_open(Request(url,headers={'Accept-Encoding':'identity'}),timeout=120)as response:
                body=response.read(c.MAX_META+1);c.require(0<len(body)<=c.MAX_META,'SDK chart exceeds metadata bound')
            digest=sha(body);c.require(not package.get('SHA256')or package['SHA256']==digest)
            path=Path(work)/package['Name'];c.require(not path.exists());path.write_bytes(body)
            return {'path':str(path),'sha256':digest,'size':len(body),'upstream_uri':url,'name':package['Name']}
        except __import__('urllib.error',fromlist=['HTTPError']).HTTPError as error:
            if error.code!=404:raise
            error.close()
    raise ValueError('original ROI chart URLs are all missing')


def derive(roi_root,roi_commit,selection,chart,checker,renderer,work,resolve_image,*,runner=subprocess.run,fetch_chart=capture_chart):
    """No image build: resolver captures registry metadata for selected tags once."""
    repo=Path(roi_root);work=Path(work)
    actual=runner(['git','rev-parse','HEAD'],cwd=str(repo),capture_output=True,timeout=30)
    c.require(actual.returncode==0 and actual.stdout.decode().strip()==roi_commit,'actual ROI checkout differs')
    source=runner(['git','show',roi_commit+':'+PACKAGER],cwd=str(repo),capture_output=True,timeout=30)
    c.require(source.returncode==0 and source.stdout==(repo/PACKAGER).read_bytes(),'ROI packager working bytes differ from fixed commit')
    chart_path=fixed(chart);fixed(renderer,256*1024**2)
    config=json.loads(fixed(selection,65536).read_bytes());plans=sdk_plans(checker,selection,work,runner=runner)
    inventory=helm_inventory(renderer['path'],chart_path,config['rainbond_version'],work,runner=runner)
    sdk_charts={};sdk_inventories={}
    for plan in plans.values():
        for package in plan:
            if not package['Name'].endswith('.tgz')or package['Name']in sdk_charts:continue
            captured=fetch_chart(package,work);c.require(captured['upstream_uri']in package['URLs'])
            fixed({'path':captured['path'],'sha256':captured['sha256']})
            sdk_charts[package['Name']]={k:v for k,v in captured.items()if k!='path'}
            sdk_inventories[package['Name']]=helm_inventory(renderer['path'],captured['path'],config['rainbond_version'],work,
                runner=runner,output_name=package['Name']+'-helm.json')
    combined=copy_inventory(inventory,sdk_inventories)
    selected=select_baseline(packager_images(source.stdout,config['rainbond_version']),combined)
    resolved={}
    for role,row in sorted(selected.items()):
        record=resolve_image(row['reference']);c.require(record['image'].split('@')[0]==row['reference'].split('@')[0])
        c.require(set(record['children'])==set(c.ARCHES)and set(record['configs'])==set(c.ARCHES));resolved[role]=record
    return {'schema_version':1,'kind':'rainbond-offline-baseline-selection','roi_source_commit':roi_commit,
        'roi_packager_sha256':sha(source.stdout),'selection_config_sha256':selection['sha256'],'chart_sha256':chart['sha256'],
        'checker_sha256':checker['sha256'],'renderer_sha256':renderer['sha256'],'sdk_plans':plans,
        'actual_helm_inventory':inventory,'actual_sdk_helm_inventories':sdk_inventories,'sdk_chart_assets':sdk_charts,
        'selection':selected,'baseline_images':resolved,'image_count':11,
        'platform_images_built':False,'test_recipe_constants_used':False}


def copy_inventory(main,others):
    values=[main,*others.values()]
    return {'schema_version':1,'kind':'actual-helm-image-inventory','actual_helm_sdk_render':True,
        'rendered_manifests_sha256':sha(canonical(values)),'images':sorted({image for value in values for image in value['images']})}
