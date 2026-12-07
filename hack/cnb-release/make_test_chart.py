"""Freeze actual test-image overrides into a local chart; never publish a chart."""
import argparse,hashlib,io,json,re,tarfile
from pathlib import Path,PurePosixPath


def make_chart(baseline,baseline_sha,provenance,output):
    raw=Path(baseline).read_bytes()
    if hashlib.sha256(raw).hexdigest()!=baseline_sha:raise ValueError('baseline chart checksum differs')
    if type(provenance.get('test_only'))is not bool:raise ValueError('explicit original image producer mode required')
    if provenance['test_only']is False and provenance.get('kind')!='rainbond-offline-platform-view':raise ValueError('ordinary producer requires the normal release adapter')
    records={**provenance['images'],**provenance['baseline_images']};files={};seen=set();changes=[];total=0
    with tarfile.open(fileobj=io.BytesIO(raw),mode='r:gz')as source:
        for member in source:
            path=PurePosixPath(member.name)
            if path.is_absolute()or '..'in path.parts or not path.parts or path.parts[0]!='rainbond':raise ValueError('unsafe baseline chart path')
            if member.isdir():continue
            total+=member.size
            if not member.isfile()or member.name in files or not 0<=member.size<=4*1024**2 or total>32*1024**2 or len(files)>=4096:raise ValueError('linked, duplicate or oversized chart member')
            data=source.extractfile(member).read()
            if member.name.endswith(('templates/deployment.yaml','templates/rbdcomponent_helm.yaml')):
                lines=[]
                for line in data.decode().splitlines():
                    if re.match(r'^\s+image:',line):
                        prefix,value=line.split('image:',1);parts=value.strip().split('@');replacement=[]
                        for part in parts:
                            match=re.fullmatch(r'{{\s*[.]Values[.]Cluster[.]rainbondImageRepository\s*}}/([a-z0-9-]+):(.+)',part)
                            if match is None or match[1]not in records:raise ValueError('unreviewed chart image expression: '+member.name)
                            name=match[1];image=records[name]['image'];replacement.append(image.split('@',1)[0] if len(parts)>1 else image);seen.add(name)
                        line=prefix+'image: '+'@'.join(replacement);changes.append({'file':member.name,'images':[records[re.search(r'}}/([a-z0-9-]+):',part)[1]]['image'] for part in parts]})
                        lines.append(line)
                        if any('/rbd-worker:'in part for part in parts):
                            # The exact existing operator merges RbdComponent.spec.env into worker env.
                            lines += ['    env:','    - name: PROBE_MESH_IMAGE_NAME','      value: '+json.dumps(records['rbd-init-probe']['image'])]
                            seen.add('rbd-init-probe')
                    elif re.match(r'^\s+imagePullPolicy:',line):lines.append(line.split('imagePullPolicy:',1)[0]+'imagePullPolicy: Never')
                    else:lines.append(line)
                data=('\n'.join(lines)+'\n').encode()
            elif member.name=='rainbond/Chart.yaml'and provenance['test_only']:
                updates={'version':'0.0.0-cnb-test.'+provenance['cnb_snapshot'],'appVersion':provenance['tag'],'description':'Isolated Rainbond platform test bundle; not a formal release'}
                lines=[];changed=set()
                for line in data.decode().splitlines():
                    key=line.split(':',1)[0]
                    if key in updates:line=key+': '+json.dumps(updates[key]);changed.add(key)
                    lines.append(line)
                if changed!=set(updates):raise ValueError('unexpected baseline Chart metadata')
                data=('\n'.join(lines)+'\n').encode()
            files[member.name]=(member,data)
    required={'rainbond-operator','rainbond','rbd-api','rbd-chaos','rbd-worker','rbd-mq','rbd-init-probe'}
    if not required<=seen:raise ValueError('the actual test chart does not select every core platform executor')
    with tarfile.open(output,mode='w:gz',format=tarfile.PAX_FORMAT)as archive:
        for name,(old,data)in sorted(files.items()):
            member=tarfile.TarInfo(name);member.size=len(data);member.mode=old.mode;archive.addfile(member,io.BytesIO(data))
    return {'sha256':hashlib.sha256(Path(output).read_bytes()).hexdigest(),'selected_images':sorted(seen),'changes':changes,
            'original_chart_sha256':baseline_sha,'test_only':provenance['test_only'],'cnb_descriptor_release_unchanged':True,'original_chart_published_or_replaced':False}


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--chart',required=True);parser.add_argument('--chart-sha256',required=True);parser.add_argument('--images',required=True);parser.add_argument('--output',required=True)
    a=parser.parse_args();print(json.dumps(make_chart(a.chart,a.chart_sha256,json.loads(Path(a.images).read_text()),a.output),indent=2))
