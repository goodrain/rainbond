import copy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import platform_go_applicability as a
import platform_local_go_sources as local


class LocalSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.go=shutil.which('go')
        if not cls.go or not subprocess.check_output([cls.go,'version']).decode().startswith('go version go1.27.4 '):
            raise unittest.SkipTest('actual Go1.27.4 required for the benign local-module compilation fixture')
        cls.temporary=tempfile.TemporaryDirectory();cls.addClassCleanup(cls.temporary.cleanup);cls.root=Path(cls.temporary.name).resolve();source=cls.root/'source';source.mkdir()
        cls.env={**os.environ,'GOTOOLCHAIN':'local','GOWORK':'off','GOFLAGS':'','GOPROXY':'off','GOOS':'linux','GOARCH':'amd64','CGO_ENABLED':'0',
            'GIT_CONFIG_GLOBAL':os.devnull,'GIT_CONFIG_NOSYSTEM':'1','GIT_AUTHOR_NAME':'Local Source Fixture','GIT_COMMITTER_NAME':'Local Source Fixture',
            'GIT_AUTHOR_EMAIL':'fixture@example.invalid','GIT_COMMITTER_EMAIL':'fixture@example.invalid'}
        (source/'go.mod').write_text('module github.com/goodrain/rainbond\n\ngo 1.27.4\nrequire (\n'
            'github.com/coreos/etcd v3.3.13+incompatible\ngithub.com/goodrain/rainbond-oam v0.0.0-20260616140235-3b1f45c9b5d6\n)\n'
            'replace github.com/coreos/etcd => ./third_party/coreos-etcd\nreplace github.com/goodrain/rainbond-oam => ./third_party/rainbond-oam\n')
        (source/'go.sum').write_text('');main=source/'cmd/api/main.go';main.parent.mkdir(parents=True)
        main.write_text('package main\nimport("fmt";e "github.com/coreos/etcd";o "github.com/goodrain/rainbond-oam")\nfunc main(){fmt.Println(e.Name(),o.Name())}\n')
        for name,rule in local.MANAGED.items():
            where=source/rule['replacement'][2:];where.mkdir(parents=True);(where/'go.mod').write_text('module '+name+'\n\ngo 1.27.4\n')
            (where/'fixture.go').write_text('package fixture\nfunc Name() string{return "local fixture"}\n')
            for marker in rule['markers']:(where/marker).write_text('benign managed-source fixture\n')
            if name.endswith('rainbond-oam'):
                value={'upstream_module':name,'upstream_version':'v'+rule['requested_version'],'upstream_commit':'3b1f45c9b5d684aee52c8fdf86ce36ae2c22823e',
                    'upstream_module_h1':'h1:'+'A'*43+'=','source_files_sha256':{p:a.e.file_sha(where/p)for p in('go.mod','fixture.go')},'modified_files':{}}
                (where/'UPSTREAM_PROVENANCE.json').write_text(json.dumps(value,indent=2)+'\n')
        recipe=source/'hack/contrib/docker/api/Dockerfile';recipe.parent.mkdir(parents=True);recipe.write_text('ENV CGO_ENABLED=0\nRUN go build -tags netgo -o /run/api ./cmd/api;\n')
        def command(args,cwd=source):return subprocess.check_output(list(map(str,args)),cwd=cwd,env=cls.env,stderr=subprocess.PIPE,timeout=180)
        command([cls.go,'build','-tags=netgo','./...']);command([cls.go,'vet','-tags=netgo','./...'])
        command(['git','init','-q']);command(['git','add','--all']);command(['git','-c','core.hooksPath='+os.devnull,'-c','commit.gpgsign=false','commit','-qm','test: create local source fixture'])
        cls.commit=command(['git','rev-parse','HEAD']).decode().strip();cls.work=cls.root/'work';where=cls.work/('compile-rainbond-'+cls.commit);where.mkdir(parents=True);cls.source=where/'source';source.rename(cls.source)
        cls.binary_file=cls.root/'benign-linux-binary';command([cls.go,'build','-tags=netgo','-o',cls.binary_file,'./cmd/api'],cls.source)
        cls.buildinfo=command([cls.go,'version','-m',cls.binary_file],cls.source).decode();cls.info=a.e.go_info(cls.buildinfo)
        cls.subject={'role':'rbd-api','architecture':'amd64','image':'fixture@sha256:'+'a'*64,'native_digest':'sha256:'+'a'*64,'config_digest':'sha256:'+'b'*64,'source_commit':cls.commit}
        cls.binary={'path':'run/api','original_sha256':a.e.file_sha(cls.binary_file),'unpacked_sha256':a.e.file_sha(cls.binary_file),'buildinfo':cls.info}
        digest=a.e.file_sha(cls.source/'hack/contrib/docker/api/Dockerfile')
        cls.part={'role':'rbd-api','architecture':'amd64','checkout':{'kind':'git','repository':'https://github.com/goodrain/rainbond','commit':cls.commit},
            'original_dockerfile_sha256':digest,'actual_dockerfile_sha256':digest}
        cls.receipt=a.collect(cls.subject,cls.binary,cls.part,cls.work,{'go':cls.go},cls.env)
        public=[a.e.effective_go_module(m)for m in cls.info['packages']if m not in a.e.local_go_modules(cls.info)]
        cls.raw={'SchemaVersion':2,'Results':[{'Type':'gobinary','Class':'lang-pkgs','Packages':[{'Name':m['path'],'Version':'v'+m['version']}for m in public],'Vulnerabilities':[]}]}

    # capability_id: rainbond.release.managed-local-go-source-coverage
    def test_actual_binary_preserves_requested_identity_and_local_devel_metadata(self):
        self.assertEqual(set(m['name']for m in a.e.local_go_modules(self.info)),set(local.MANAGED))
        for module in a.e.local_go_modules(self.info):
            self.assertEqual(module['requested_version'],local.MANAGED[module['name']]['requested_version'])
            self.assertEqual(module['replacement']['path'],local.MANAGED[module['name']]['replacement']);self.assertEqual(module['version'],'(devel)');self.assertEqual(module['sum'],'')
        self.assertTrue(a.verify(self.receipt,self.subject,self.binary,self.part));a.e.go_coverage(self.info,self.raw,self.receipt)
        with self.assertRaises(ValueError):a.e.go_coverage(self.info,self.raw)

    def test_missing_checkout_payload_extra_file_hash_drift_and_unregistered_links_fail(self):
        for change in('missing','extra','hash','symlink-file','symlink-root'):
            with self.subTest(change=change),tempfile.TemporaryDirectory()as folder:
                source=Path(folder)/'source';shutil.copytree(self.source,source,ignore=shutil.ignore_patterns('.git'));where=source/'third_party/coreos-etcd';file=where/'fixture.go'
                if change=='missing':file.unlink()
                elif change=='extra':(where/'unregistered.go').write_text('package fixture\n')
                elif change=='hash':file.write_text('changed fixture\n')
                elif change=='symlink-file':file.unlink();file.symlink_to(where/'go.mod')
                else:shutil.rmtree(where);where.symlink_to(source/'third_party/rainbond-oam',target_is_directory=True)
                with self.assertRaises(ValueError):local.collect(source,self.info,self.receipt['packages'],self.receipt['source_archive'])

    def test_source_archive_file_and_package_closure_cannot_be_replaced_by_flags(self):
        for change in('archive-file','module-file','package-file','source-commit','commit-object','tree','provenance','archive-missing'):
            with self.subTest(change=change):
                receipt=copy.deepcopy(self.receipt)
                if change=='archive-file':
                    archive=receipt['source_archive'];archive['files'].pop();archive['file_count']=len(archive['files']);archive['files_bytes']=sum(f['bytes']for f in archive['files']);archive['files_sha256']=a.e.sha(a.e.canonical(archive['files']))
                elif change=='module-file':receipt['local_sources']['github.com/coreos/etcd']['files'].pop()
                elif change=='package-file':
                    row=next(p for p in receipt['packages']if p.get('module',{}).get('path')=='github.com/coreos/etcd');row['source_files']=['third_party/coreos-etcd/missing.go'];receipt['packages_sha256']=a.e.sha(a.e.canonical(receipt['packages']))
                elif change=='source-commit':receipt['source_archive']['source_commit']='9'*40
                elif change=='commit-object':receipt['source_archive']['git_commit_object']+='changed metadata\n'
                elif change=='tree':receipt['source_archive']['source_tree']='9'*40
                elif change=='provenance':receipt['local_sources']['github.com/goodrain/rainbond-oam']['upstream_provenance']['source_files_sha256'].pop('fixture.go')
                else:receipt.pop('source_archive')
                with self.assertRaises(ValueError):a.verify(receipt,self.subject,self.binary,self.part)

    def test_arbitrary_local_paths_versions_and_affected_module_forks_still_fail(self):
        for change in('arbitrary-module','escape','absolute','alias','requested-version'):
            with self.subTest(change=change):
                info=copy.deepcopy(self.info);module=a.e.local_go_modules(info)[0]
                if change=='arbitrary-module':module['name']='example.invalid/arbitrary'
                elif change=='requested-version':module['requested_version']='9.9.9'
                else:module['replacement']['path']={'escape':'../outside','absolute':'/tmp/outside','alias':'./third_party/../third_party/coreos-etcd'}[change]
                with self.assertRaises(ValueError):local.verify(info,self.receipt)
        for name in('github.com/docker/docker','github.com/oam-dev/kubevela'):
            with self.assertRaises(ValueError):a.e.go_info(self.buildinfo.replace('github.com/coreos/etcd',name))

    def test_remote_replacement_preserves_original_request_and_effective_scanner_identity(self):
        requested='h1:'+'A'*43+'=';effective='h1:'+'B'*43+'='
        info=a.e.go_info('fixture: go1.27.4\n\tdep\texample.invalid/original\tv1.0.0\t'+requested+'\n\t=>\texample.invalid/effective\tv2.0.0\t'+effective+'\n')
        row=info['packages'][1];self.assertEqual(row['name'],'example.invalid/original');self.assertEqual(row['requested_version'],'1.0.0');self.assertEqual(row['requested_sum'],requested)
        self.assertEqual(row['replacement'],{'path':'example.invalid/effective','version':'2.0.0','sum':effective})
        raw={'Results':[{'Type':'gobinary','Packages':[{'Name':'stdlib','Version':'1.27.4'},{'Name':'example.invalid/effective','Version':'2.0.0'}]}]};a.e.go_coverage(info,raw)
        with self.assertRaises(ValueError):a.e.go_info('fixture: go1.27.4\n\tdep\texample.invalid/original\tv1.0.0\n\t=>\t./unversioned\n')

    def test_archive_rejects_unregistered_symlink_and_unsafe_names_without_extracting(self):
        for name,kind in[('third_party/coreos-etcd/link','link'),('../escape','file'),('/absolute','file')]:
            with self.subTest(name=name),tempfile.TemporaryDirectory()as folder:
                archive=Path(folder)/'bad.tar'
                with tarfile.open(archive,'w',format=tarfile.PAX_FORMAT,pax_headers={'comment':self.commit})as stream:
                    member=tarfile.TarInfo(name)
                    if kind=='link':member.type=tarfile.SYMTYPE;member.linkname='../../outside';stream.addfile(member)
                    else:member.size=1;stream.addfile(member,io.BytesIO(b'x'))
                with self.assertRaises(ValueError):local.read_archive(archive,self.commit,self.receipt['source_tree'],self.receipt['source_archive']['git_commit_object'])

    def test_other_high_findings_are_not_waived_by_local_source_coverage(self):
        raw=copy.deepcopy(self.raw);raw['Results'][0]['Target']='run/api';raw['Results'][0]['Vulnerabilities']=[{'PkgName':'github.com/coreos/etcd','InstalledVersion':'(devel)','Severity':'HIGH','VulnerabilityID':'CVE-unassessed'}]
        remaining,assessments=a.decisions(raw,self.subject,[self.binary],{self.binary['path']:self.receipt},self.part)
        self.assertEqual(len(remaining),1);self.assertEqual(assessments,[])

    def test_actual_benign_elf_reaches_source_review_even_without_an_advisory(self):
        import platform_runtime_security as gate
        def archive(files):
            result=io.BytesIO()
            with tarfile.open(fileobj=result,mode='w')as stream:
                for name,body in files.items():
                    member=tarfile.TarInfo(name);member.size=len(body);stream.addfile(member,io.BytesIO(body))
            return result.getvalue()
        binary_bytes=self.binary_file.read_bytes();self.assertNotIn(b'UPX!',binary_bytes)
        flat=archive({'lib/apk/db/installed':b'P:openssl\nV:3.3.7-r0\n\n','run/api':binary_bytes})
        config=a.e.canonical({'os':'linux','architecture':'amd64','rootfs':{'diff_ids':['sha256:'+a.e.sha(flat)]}})
        native={'schemaVersion':2,'config':{'digest':'sha256:'+a.e.sha(config)},'layers':[{'digest':'sha256:'+a.e.sha(flat),'size':len(flat)}]}
        subject={**self.subject,'config_digest':'sha256:'+a.e.sha(config),'native_digest':'sha256:'+a.e.sha(a.e.canonical(native)),'manifest':native}
        legacy=archive({'config.json':config,'layer.tar':flat,'manifest.json':a.e.canonical([{'Config':'config.json','Layers':['layer.tar']}])})
        real_command=gate.tools_api.command
        def command(args,env,**kwargs):
            values=list(map(str,args))
            if values[:2]==['crane','pull']:Path(values[3]).write_bytes(legacy);return SimpleNamespace(returncode=0,stdout=b'')
            if values[:2]==['crane','export']:Path(values[3]).write_bytes(flat);return SimpleNamespace(returncode=0,stdout=b'')
            return real_command(args,env,**kwargs)
        def trivy(tools,env,cache,kind,target,output):
            if Path(target).name.startswith('go-'):
                raw=copy.deepcopy(self.raw);raw['ArtifactType']='filesystem';raw['Results'][0]['Target']='binary'
            else:
                raw={'SchemaVersion':2,'ArtifactType':'container_image'if kind=='image'else'filesystem',
                    'Results':[{'Class':'os-pkgs','Type':'alpine','Packages':[{'Name':'openssl','Version':'3.3.7-r0'}],'Vulnerabilities':[]}]}
                if kind=='image':raw['Metadata']={'ImageID':subject['config_digest'],'ImageConfig':{'os':'linux','architecture':'amd64'}}
            Path(output).write_bytes(a.e.canonical(raw))
        tools={'go':self.go,'crane':'crane','upx':'upx','trivy':'trivy'}
        def compile_evidence(binary):return a.collect(subject,binary,self.part,self.work,tools,self.env),self.part
        for with_source in(True,False):
            with self.subTest(with_source=with_source),tempfile.TemporaryDirectory()as folder:
                root=Path(folder);work=root/'work';out=root/'proof';work.mkdir();out.mkdir();cache=root/'cache';(cache/'db').mkdir(parents=True)
                (cache/'db/trivy.db').write_bytes(b'fixture vulnerability DB');(cache/'db/metadata.json').write_text('{"Version":2,"UpdatedAt":"2026-12-07T00:00:00Z"}')
                with patch.object(gate.tools_api,'command',side_effect=command),patch.object(gate.tools_api,'trivy',side_effect=trivy),patch.object(gate.shutil,'disk_usage',return_value=SimpleNamespace(free=20*1024**3)):
                    if not with_source:
                        with self.assertRaises(ValueError):gate.scan_subject(subject,work,out,tools,self.env,cache,gate.tools_api.db_manifest(cache))
                    else:
                        result=gate.scan_subject(subject,work,out,tools,self.env,cache,gate.tools_api.db_manifest(cache),compile_evidence)
                        self.assertTrue(result['ready']);self.assertEqual(result['not_affected'],[])
                        receipt=json.loads(Path(result['go_binaries'][0]['compile_inventory']['file']).read_bytes());self.assertEqual(set(receipt['local_sources']),set(local.MANAGED))

    def test_publication_requires_the_same_local_source_archive_and_census(self):
        import platform_runtime_security as gate
        from platform_runtime_security_test import PlatformSecurityTests
        proof,_,value,raws=PlatformSecurityTests().fixture();proof['source_origins']['rainbond']['commit']=self.commit
        for name in('rbd-api','rbd-chaos','rbd-worker','rbd-mq','rbd-init-probe'):proof['images'][name]['source_commit']=self.commit
        for row in value['subjects']:
            if row['subject']['role']in('rbd-api','rbd-chaos','rbd-worker','rbd-mq','rbd-init-probe'):row['subject']['source_commit']=self.commit
        value['source_commits']=gate.upgrade_release_gate.source_commits(proof);row=next(r for r in value['subjects']if r['subject']['role']=='rbd-api'and r['subject']['architecture']=='amd64')
        part={**self.part,'kind':'rainbond-platform-native-part','producer':proof['producer']};part_body=a.e.canonical(part)
        proof['native_parts']={'rbd-api/amd64':{'sha256':a.e.sha(part_body),'size':len(part_body)}}
        receipt=copy.deepcopy(self.receipt);receipt['binding']=a.binding(row['subject'],self.binary);receipt['native_part_sha256']=a.e.sha(part_body)
        def save(name,body):
            raws[name]=body;return {'file':name,'sha256':a.e.sha(body),'size':len(body)}
        binary={**copy.deepcopy(self.binary),'scan':save('local-binary-scan.json',a.e.canonical(self.raw)),'compile_inventory':save('local-source-proof.json',a.e.canonical(receipt))};row['go_binaries']=[binary]
        self.assertTrue(gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__,lambda ref:part_body))
        for change in('source-missing','archive-file-missing','package-source-missing'):
            with self.subTest(change=change):
                bad=copy.deepcopy(value);files=copy.deepcopy(raws);record=next(r for r in bad['subjects']if r['subject']['role']=='rbd-api'and r['subject']['architecture']=='amd64')['go_binaries'][0]
                if change=='source-missing':record.pop('compile_inventory')
                else:
                    altered=copy.deepcopy(receipt)
                    if change=='archive-file-missing':altered['source_archive']['files'].pop()
                    else:altered['local_sources']['github.com/coreos/etcd']['package_census'].pop()
                    body=a.e.canonical(altered);ref=record['compile_inventory'];files[ref['file']]=body;ref.update(sha256=a.e.sha(body),size=len(body))
                with self.assertRaises(ValueError):gate.validate(bad,proof,{'file_sha256':'f'*64},files.__getitem__,lambda ref:part_body)


if __name__=='__main__':unittest.main()
