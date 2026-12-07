import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import platform_go_applicability as a


class ApplicabilityTests(unittest.TestCase):
    def fixture(self):
        subject={'role':'rbd-api','architecture':'amd64','image':'image@sha256:'+'a'*64,'native_digest':'sha256:'+'a'*64,
            'config_digest':'sha256:'+'b'*64,'source_commit':'c'*40}
        modules=[{'name':rule['module'],'version':rule['versions'][-1],'sum':'h1:'+'A'*43+'='}for rule in (a.RULES['CVE-2026-41567'],a.RULES['CVE-2026-55108'])]
        info={'version':'1.27.4','path':'github.com/goodrain/rainbond/cmd/api','raw_buildinfo_sha256':'d'*64,
            'settings':{'GOOS':'linux','GOARCH':'amd64','CGO_ENABLED':'1','-tags':'netgo,sqlite_omit_load_extension'},'packages':modules}
        binary={'path':'run/rainbond-api','original_sha256':'e'*64,'unpacked_sha256':'f'*64,'buildinfo':info}
        part={'role':'rbd-api','architecture':'amd64','checkout':{'kind':'git','repository':'https://github.com/goodrain/rainbond','commit':'c'*40},
            'original_dockerfile_sha256':'1'*64,'actual_dockerfile_sha256':'1'*64}
        rows=[{'path':info['path'],'name':'main','imports':[m['name']+'/client'for m in modules]}]
        rows +=[{'path':m['name']+'/client','name':'client','imports':[],
            'module':{'path':m['name'],'effective_path':m['name'],'version':m['version'],'sum':m['sum'],'main':False}}for m in modules]
        receipt={'schema_version':1,'kind':'rainbond-go-compile-package-inventory','binding':a.binding(subject,binary),'source_repository':'goodrain/rainbond',
            'source_tree':'2'*40,'native_part_sha256':a.e.sha(a.e.canonical(part)),'recipe_sha256':'1'*64,'go_mod_sha256':'3'*64,'go_sum_sha256':'4'*64,
            'go_version':'1.27.4','build':{'entrypoint':'./cmd/api','options':a.options(info)},'exit_code':0,'packages':rows,
            'packages_sha256':a.e.sha(a.e.canonical(rows)),'package_count':len(rows),'go_list_stdout_sha256':'5'*64,'candidate_code_executed':False,
            'official_modules':{m['name']:{'version':m['version'],'sum':m['sum'],'go_mod_sum':m['sum'],'checksum_database':'sum.golang.org'}for m in modules}}
        raw={'SchemaVersion':2,'Results':[{'Target':binary['path'],'Type':'gobinary','Class':'lang-pkgs','Vulnerabilities':[
            {'VulnerabilityID':name,'PkgName':r['module'],'InstalledVersion':'v'+r['versions'][-1],'Severity':'HIGH'}for name,r in a.RULES.items()]}]}
        return subject,binary,part,receipt,raw

    # capability_id: rainbond.release.go-package-applicability
    def test_three_exact_reviewed_findings_receive_subject_bound_assessments_without_raw_rewrite(self):
        subject,binary,part,receipt,raw=self.fixture();before=a.e.canonical(raw)
        remaining,assessments=a.decisions(raw,subject,[binary],{binary['path']:receipt},part)
        self.assertEqual(remaining,[]);self.assertEqual(len(assessments),3);self.assertEqual(a.e.canonical(raw),before)
        for row in assessments:self.assertEqual(row['binding'],a.binding(subject,binary));self.assertEqual(row['justification'],'vulnerable_code_not_present')

    def test_source_flags_go_version_binary_arch_or_digest_drift_fails_closed(self):
        for key in ('source_commit','config_digest','native_digest','original_sha256','unpacked_sha256','go_version','CGO_ENABLED','tags','recipe','incomplete'):
            with self.subTest(key=key):
                subject,binary,part,receipt,raw=self.fixture()
                if key in subject:subject[key]='9'*40 if key=='source_commit'else'sha256:'+'9'*64
                elif key in binary:binary[key]='9'*64
                elif key=='go_version':receipt['go_version']='1.26.10'
                elif key=='CGO_ENABLED':receipt['build']['options']['environment'][key]='0'
                elif key=='tags':receipt['build']['options']['tags']=[]
                elif key=='recipe':receipt['recipe_sha256']='9'*64
                else:receipt['exit_code']=1
                with self.assertRaises(ValueError):a.decisions(raw,subject,[binary],{binary['path']:receipt},part)

    def test_present_affected_package_and_descendant_remain_blocking(self):
        for path in ('github.com/docker/docker/daemon','github.com/docker/docker/daemon/graphdriver','github.com/oam-dev/kubevela/pkg/controller/utils'):
            subject,binary,part,receipt,raw=self.fixture();receipt['packages'].append({'path':path,'name':'affected','imports':[]});receipt['package_count']+=1;receipt['packages_sha256']=a.e.sha(a.e.canonical(receipt['packages']))
            remaining,assessments=a.decisions(raw,subject,[binary],{binary['path']:receipt},part)
            self.assertTrue(remaining);self.assertLess(len(assessments),3)

    def test_missing_closure_duplicate_packages_forks_or_checksum_drift_fail_closed(self):
        for change in ('closure','duplicate','fork','version','sum','checksum-db','module-missing'):
            with self.subTest(change=change):
                subject,binary,part,receipt,raw=self.fixture()
                if change=='closure':receipt['packages'].pop()
                elif change=='duplicate':receipt['packages'].append(copy.deepcopy(receipt['packages'][0]))
                elif change=='fork':receipt['packages'][1]['module']['effective_path']='example.invalid/fork'
                elif change in('version','sum'):receipt['packages'][1]['module'][change]='changed'
                elif change=='checksum-db':next(iter(receipt['official_modules'].values()))['checksum_database']='off'
                else:receipt['packages'][1].pop('module')
                receipt['package_count']=len(receipt['packages']);receipt['packages_sha256']=a.e.sha(a.e.canonical(receipt['packages']))
                with self.assertRaises(ValueError):a.decisions(raw,subject,[binary],{binary['path']:receipt},part)

    def test_unknown_advisory_version_target_language_or_missing_receipt_never_inherits_assessment(self):
        for change in('advisory','version','target','language','receipt','source-only'):
            with self.subTest(change=change):
                subject,binary,part,receipt,raw=self.fixture();target=raw['Results'][0]
                if change=='advisory':target['Vulnerabilities'][0]['VulnerabilityID']='CVE-unreviewed'
                elif change=='version':target['Vulnerabilities'][0]['InstalledVersion']='v26.0.0+incompatible'
                elif change=='target':target['Target']='run/another-binary'
                elif change=='language':target['Type']='python-pkg'
                elif change=='source-only':receipt={'rows':['source-only']}
                if change=='source-only':
                    with self.assertRaises(ValueError):a.decisions(raw,subject,[binary],{binary['path']:receipt},part)
                else:self.assertTrue(a.decisions(raw,subject,[binary],{}if change=='receipt'else{binary['path']:receipt},part)[0])

    def test_inventory_parser_rejects_truncation_errors_missing_dependency_and_duplicate_rows(self):
        good={'ImportPath':'main','Name':'main','Imports':[]};self.assertEqual(len(a.inventory(json.dumps(good).encode(),'main')),1)
        for rows in ([{**good,'Incomplete':True}],[{**good,'Error':{'Err':'failure'}}],[{**good,'Imports':['missing']}],[good,good]):
            with self.assertRaises(ValueError):a.inventory(''.join(json.dumps(r)for r in rows).encode(),'main')
        with self.assertRaises(ValueError):a.inventory(b'{','main')

    def test_recipe_tags_and_cgo_must_match_actual_buildinfo(self):
        _,binary,_,_,_=self.fixture();info=binary['buildinfo']
        body=b'ENV CGO_ENABLED=1\nRUN go build -tags "sqlite_omit_load_extension netgo" -ldflags "-w -s" -o /run/api ./cmd/api;\n'
        self.assertEqual(a.recipe_build(body,info)['entrypoint'],'./cmd/api')
        for changed in (body.replace(b'CGO_ENABLED=1',b'CGO_ENABLED=0'),body.replace(b'sqlite_omit_load_extension netgo',b'netgo'),body+b'RUN go build ./cmd/other\n',b'ENV GOFLAGS=-overlay=unknown.json\n'+body):
            with self.assertRaises(ValueError):a.recipe_build(changed,info)

    def test_collector_uses_same_actual_source_recipe_and_flags_and_official_sumdb_outside_source(self):
        subject,binary,part,receipt,raw=self.fixture();calls=[]
        with tempfile.TemporaryDirectory()as folder:
            work=Path(folder);source=work/('compile-rainbond-'+'c'*40)/'source';source.mkdir(parents=True)
            recipe=source/'hack/contrib/docker/api/Dockerfile';recipe.parent.mkdir(parents=True)
            recipe.write_bytes(b'ENV CGO_ENABLED=1\nRUN go build -tags "sqlite_omit_load_extension netgo" -o /run/api ./cmd/api;\n')
            part['actual_dockerfile_sha256']=part['original_dockerfile_sha256']=a.e.file_sha(recipe)
            (source/'go.mod').write_text('module github.com/goodrain/rainbond\n');(source/'go.sum').write_text('fixture checksum entries\n')
            def command(args,env,**kwargs):
                args=list(map(str,args));calls.append((args,env));self.assertNotIn('GH_TOKEN',env);self.assertEqual(env['GOSUMDB'],'sum.golang.org')
                if args[0]=='git':value='2'*40 if args[-1]=='HEAD^{tree}'else'c'*40 if args[-1]=='HEAD'else''
                elif args[1:]==['version']:value='go version go1.27.4 linux/amd64\n'
                elif 'download'in args:
                    self.assertEqual(Path(args[2]).name,'official');name=args[-1].split('@')[0];module=receipt['official_modules'][name]
                    value=json.dumps({'Path':name,'Version':'v'+module['version'],'Sum':module['sum'],'GoModSum':module['go_mod_sum']})
                elif 'list'in args:
                    self.assertIn('-tags=netgo,sqlite_omit_load_extension',args)
                    values=[]
                    for row in receipt['packages']:
                        item={'ImportPath':row['path'],'Name':row['name'],'Imports':row['imports']}
                        if'module'in row:
                            m=row['module'];item['Module']={'Path':m['path'],'Version':'v'+m['version'],'Sum':m['sum']}
                        values.append(json.dumps(item))
                    value=''.join(values)
                elif args[-2:]==['mod','verify']:value='all modules verified\n'
                else:self.fail('unexpected command: '+repr(args))
                return SimpleNamespace(stdout=value.encode(),returncode=0)
            with patch.object(a.tools_api,'command',side_effect=command):actual=a.collect(subject,binary,part,work,{'go':'go'},{'GH_TOKEN':'$GITHUB_TOKEN'})
            self.assertTrue(a.verify(actual,subject,binary,part));self.assertTrue(calls);self.assertFalse(any('build'in args for args,_ in calls))

    def test_publication_rechecks_original_native_part_and_complete_inventory_against_unchanged_raw(self):
        import platform_runtime_security as gate
        from platform_runtime_security_test import PlatformSecurityTests
        proof,_,value,raws=PlatformSecurityTests().fixture();row=next(r for r in value['subjects']if r['subject']['role']=='rbd-api'and r['subject']['architecture']=='amd64')
        subject=row['subject'];_,binary,part,receipt,raw=self.fixture()
        binary['buildinfo']['packages'].append({'name':'stdlib','version':'1.27.4'})
        part.update(kind='rainbond-platform-native-part',producer=proof['producer']);part['checkout']['commit']=subject['source_commit']
        part_body=a.e.canonical(part);part_ref={'sha256':a.e.sha(part_body),'size':len(part_body)};proof['native_parts']={'rbd-api/amd64':part_ref}
        receipt['binding']=a.binding(subject,binary);receipt['native_part_sha256']=a.e.sha(a.e.canonical(part))
        raw['Results'][0]['Packages']=[{'Name':m['name'],'Version':'v'+m['version']}for m in binary['buildinfo']['packages']]
        def save(name,body):
            raws[name]=body;return {'file':name,'sha256':a.e.sha(body),'size':len(body)}
        binary['scan']=save('reviewed-binary.json',a.e.canonical(raw));binary['compile_inventory']=save('complete-inventory.json',a.e.canonical(receipt));row['go_binaries']=[binary]
        row['not_affected']=a.decisions(raw,subject,[binary],{binary['path']:receipt},part,derivative=binary,raw_sha256=binary['scan']['sha256'])[1]
        original=copy.deepcopy(raws)
        self.assertTrue(gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__,lambda ref:part_body));self.assertEqual(raws,original)
        for change in('assessment','receipt-missing','raw-high','original-native','compile-flags'):
            with self.subTest(change=change):
                bad=copy.deepcopy(value);badrow=next(r for r in bad['subjects']if r['subject']['role']=='rbd-api'and r['subject']['architecture']=='amd64');files=copy.deepcopy(raws);native=part_body
                if change=='assessment':badrow['not_affected'][0]['status']='affected'
                elif change=='receipt-missing':badrow['go_binaries'][0].pop('compile_inventory')
                elif change=='original-native':native=a.e.canonical({**part,'role':'rbd-worker'})
                else:
                    if change=='raw-high':
                        altered=copy.deepcopy(raw);altered['Results'][0]['Vulnerabilities'].append({'VulnerabilityID':'CVE-unreviewed','PkgName':'stdlib','InstalledVersion':'v1.27.4','Severity':'HIGH'});ref=badrow['go_binaries'][0]['scan']
                    else:
                        altered=copy.deepcopy(receipt);altered['build']['options']['tags']=[];ref=badrow['go_binaries'][0]['compile_inventory']
                    data=a.e.canonical(altered);files[ref['file']]=data;ref.update(sha256=a.e.sha(data),size=len(data))
                with self.assertRaises(ValueError):gate.validate(bad,proof,{'file_sha256':'f'*64},files.__getitem__,lambda ref:native)


if __name__=='__main__':unittest.main()
