import copy
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import platform_go_applicability as a


class CliLinuxTests(unittest.TestCase):
    def fixture(self,arch='amd64'):
        from platform_go_applicability_test import ApplicabilityTests
        subject,binary,part,receipt,raw=ApplicabilityTests().fixture();subject['architecture']=arch;part['architecture']=arch;binary['buildinfo']['settings']['GOARCH']=arch
        header=bytearray(64);header[:9]=b'\x7fELF\x02\x01\x01\x00\x00';struct.pack_into('<HHI',header,16,2,62 if arch=='amd64'else 183,1)
        struct.pack_into('<Q',header,32,64);struct.pack_into('<HHH',header,52,64,56,1)
        binary['physical_binary']={'sha256':binary['unpacked_sha256'],'bytes':4096,'header_hex':header.hex(),'header_sha256':a.e.sha(header)}
        cli={'name':'github.com/docker/cli','version':'25.0.1+incompatible','sum':'h1:'+'C'*43+'='};binary['buildinfo']['packages'].append(cli)
        receipt['packages'][0]['imports'].append('github.com/docker/cli/cli-plugins/manager')
        receipt['packages'].append({'path':'github.com/docker/cli/cli-plugins/manager','name':'manager','imports':[],
            'module':{'path':cli['name'],'effective_path':cli['name'],'version':cli['version'],'sum':cli['sum'],'main':False}})
        receipt['official_modules'][cli['name']]={'version':cli['version'],'sum':cli['sum'],'go_mod_sum':cli['sum'],'checksum_database':'sum.golang.org'}
        receipt['package_count']=len(receipt['packages']);receipt['packages_sha256']=a.e.sha(a.e.canonical(receipt['packages']))
        receipt['binding']=a.binding(subject,binary);receipt['build']['options']=a.options(binary['buildinfo']);receipt['native_part_sha256']=a.e.sha(a.e.canonical(part))
        raw['Results'][0]['Vulnerabilities']=[{'VulnerabilityID':'CVE-2025-15558','PkgName':cli['name'],'InstalledVersion':'v'+cli['version'],'Severity':'HIGH'}]
        return subject,binary,part,receipt,raw

    def blocked(self,subject,binary,part,receipt,raw):
        try:return bool(a.decisions(raw,subject,[binary],{binary['path']:receipt},part)[0])
        except ValueError:return True

    # capability_id: rainbond.release.docker-cli-linux-applicability
    def test_exact_cli_advisory_linux_elf_is_bound_per_native_arch_even_when_manager_is_compiled(self):
        self.assertNotIn('CVE-2025-15558',a.RULES)
        for arch in('amd64','arm64'):
            with self.subTest(arch=arch):
                subject,binary,part,receipt,raw=self.fixture(arch);before=a.e.canonical(raw)
                remaining,assessed=a.decisions(raw,subject,[binary],{binary['path']:receipt},part)
                self.assertEqual(remaining,[]);self.assertEqual(len(assessed),1);self.assertEqual(a.e.canonical(raw),before)
                self.assertEqual(assessed[0]['condition'],'windows_only');self.assertEqual(assessed[0]['observed_platform']['goarch'],arch)

    def test_unknown_or_mismatched_physical_header_and_go_platform_remain_blocking(self):
        for change in('missing','pe','32bit','big-endian','foreign-abi','wrong-cpu','truncated','small-file','hash','goos','goarch'):
            with self.subTest(change=change):
                subject,binary,part,receipt,raw=self.fixture();physical=binary['physical_binary'];header=bytearray.fromhex(physical['header_hex'])
                if change=='missing':binary.pop('physical_binary')
                elif change=='pe':header[:4]=b'MZ\x00\x00'
                elif change=='32bit':header[4]=1
                elif change=='big-endian':header[5]=2
                elif change=='foreign-abi':header[7]=9
                elif change=='wrong-cpu':struct.pack_into('<H',header,18,183)
                elif change=='truncated':header=header[:20]
                elif change=='small-file':physical['bytes']=64
                elif change=='hash':physical['sha256']='9'*64
                elif change=='goos':binary['buildinfo']['settings']['GOOS']='windows'
                else:binary['buildinfo']['settings']['GOARCH']='arm64'
                if change!='missing':physical.update(header_hex=header.hex(),header_sha256=a.e.sha(header))
                receipt['binding']=a.binding(subject,binary)
                self.assertTrue(self.blocked(subject,binary,part,receipt,raw))

    def test_exact_module_version_finding_and_official_checksum_are_required(self):
        for change in('module-name','version','advisory','unknown-severity','fork','checksum','source','recipe','binary'):
            with self.subTest(change=change):
                subject,binary,part,receipt,raw=self.fixture();finding=raw['Results'][0]['Vulnerabilities'][0]
                if change=='module-name':finding['PkgName']='github.com/docker/cli-extra'
                elif change=='version':finding['InstalledVersion']='v26.0.0+incompatible'
                elif change=='advisory':finding['VulnerabilityID']='CVE-other-cli'
                elif change=='unknown-severity':finding['Severity']='UNKNOWN'
                elif change=='fork':binary['buildinfo']['packages'][-1]['replacement']={'path':'example.invalid/cli-fork','version':'25.0.1+incompatible','sum':'h1:'+'C'*43+'='}
                elif change=='checksum':receipt['official_modules']['github.com/docker/cli']['sum']='h1:'+'D'*43+'='
                elif change=='source':receipt['binding']['source_commit']='9'*40
                elif change=='recipe':receipt['recipe_sha256']='9'*64
                else:binary['unpacked_sha256']='9'*64
                self.assertTrue(self.blocked(subject,binary,part,receipt,raw))

    def test_containerd_and_other_highs_are_not_covered_by_cli_platform_rule(self):
        subject,binary,part,receipt,raw=self.fixture()
        for advisory in('CVE-2026-46680','CVE-2026-53488'):
            raw['Results'][0]['Vulnerabilities'].append({'VulnerabilityID':advisory,'PkgName':'github.com/containerd/containerd','InstalledVersion':'v1.7.29','Severity':'HIGH'})
        remaining,assessed=a.decisions(raw,subject,[binary],{binary['path']:receipt},part)
        self.assertEqual({r['advisory']for r in remaining},{'CVE-2026-46680','CVE-2026-53488'});self.assertEqual(len(assessed),1)

    def test_publication_recomputes_cli_platform_assessment_from_original_native_and_physical_binding(self):
        import platform_runtime_security as gate
        from platform_runtime_security_test import PlatformSecurityTests
        proof,_,value,raws=PlatformSecurityTests().fixture();row=next(r for r in value['subjects']if r['subject']['role']=='rbd-api'and r['subject']['architecture']=='amd64')
        subject=row['subject'];_,binary,part,receipt,raw=self.fixture();binary['buildinfo']['packages'].append({'name':'stdlib','version':'1.27.4'})
        part.update(kind='rainbond-platform-native-part',producer=proof['producer']);part['checkout']['commit']=subject['source_commit'];native=a.e.canonical(part)
        proof['native_parts']={'rbd-api/amd64':{'sha256':a.e.sha(native),'size':len(native)}};receipt['binding']=a.binding(subject,binary);receipt['native_part_sha256']=a.e.sha(native)
        raw['Results'][0]['Packages']=[{'Name':m['name'],'Version':'v'+m['version']}for m in binary['buildinfo']['packages']]
        def save(name,body):raws[name]=body;return {'file':name,'sha256':a.e.sha(body),'size':len(body)}
        binary['scan']=save('cli-scan.json',a.e.canonical(raw));binary['compile_inventory']=save('cli-inventory.json',a.e.canonical(receipt));row['go_binaries']=[binary]
        row['not_affected']=a.decisions(raw,subject,[binary],{binary['path']:receipt},part,derivative=binary,raw_sha256=binary['scan']['sha256'])[1]
        self.assertTrue(gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__,lambda ref:native))
        for change in('missing-header','changed-header','changed-assessment','missing-receipt'):
            with self.subTest(change=change):
                bad=copy.deepcopy(value);target=next(r for r in bad['subjects']if r['subject']['role']=='rbd-api'and r['subject']['architecture']=='amd64');go=target['go_binaries'][0]
                if change=='missing-header':go.pop('physical_binary')
                elif change=='changed-header':go['physical_binary']['header_hex']='00'*64
                elif change=='changed-assessment':target['not_affected'][0]['condition']='unverified'
                else:go.pop('compile_inventory')
                with self.assertRaises(ValueError):gate.validate(bad,proof,{'file_sha256':'f'*64},raws.__getitem__,lambda ref:native)

    def test_cli_only_scan_triggers_current_source_receipt_and_keeps_original_finding(self):
        import platform_runtime_security as gate
        from platform_scan_execution_test import ExecutionTests
        with tempfile.TemporaryDirectory()as folder:
            root=Path(folder);subject,work,out,cache,db,original_command,original_trivy,calls=ExecutionTests().fixture(root,go=True)
            _,model,part,receipt,raw=self.fixture();subject.update(native_digest='sha256:'+'a'*64,source_commit='c'*40)
            cli=model['buildinfo']['packages'][-1];info_text=('fixture: go1.27.4\n\tpath\t'+model['buildinfo']['path']+'\n\tdep\t'+cli['name']+'\tv'+cli['version']+'\t'+cli['sum']+
                '\n\tbuild\tGOOS=linux\n\tbuild\tGOARCH=amd64\n\tbuild\tCGO_ENABLED=1\n\tbuild\t-tags=netgo,sqlite_omit_load_extension\n')
            cli_package=receipt['packages'][-1];receipt['packages']=[receipt['packages'][0],cli_package];receipt['packages'][0]['imports']=[cli_package['path']]
            receipt['package_count']=2;receipt['packages_sha256']=a.e.sha(a.e.canonical(receipt['packages']));receipt['official_modules']={cli['name']:receipt['official_modules'][cli['name']]};requested=[]
            payload=bytes.fromhex(model['physical_binary']['header_hex'])+bytes(4096-64)
            def command(args,env,**kwargs):
                values=list(map(str,args))
                if values[:2]==['upx','-d']:Path(values[2]).write_bytes(payload);return SimpleNamespace(returncode=0,stdout=b'')
                if values[:3]==['go','version','-m']:return SimpleNamespace(returncode=0,stdout=info_text.encode())
                return original_command(args,env,**kwargs)
            def trivy(tools,env,cache,kind,target,output):
                if Path(target).name.startswith('go-'):
                    value=copy.deepcopy(raw);value['ArtifactType']='filesystem';value['Results'][0]['Target']='binary'
                    value['Results'][0]['Packages']=[{'Name':'stdlib','Version':'v1.27.4'},{'Name':cli['name'],'Version':'v'+cli['version']}];Path(output).write_bytes(a.e.canonical(value))
                else:original_trivy(tools,env,cache,kind,target,output)
            def compile_evidence(binary):
                requested.append(binary['path']);value=copy.deepcopy(receipt);value['binding']=a.binding(subject,binary);return value,part
            with patch.object(gate.tools_api,'command',side_effect=command),patch.object(gate.tools_api,'trivy',side_effect=trivy),patch.object(gate.shutil,'disk_usage',return_value=SimpleNamespace(free=20*1024**3)):
                result=gate.scan_subject(subject,work,out,{'crane':'crane','go':'go','upx':'upx','trivy':'trivy'},{},cache,db,compile_evidence)
            self.assertEqual(requested,['run/api']);self.assertTrue(result['ready']);self.assertEqual([r['advisory']for r in result['not_affected']],['CVE-2025-15558'])
            scanned=json.loads(Path(result['go_binaries'][0]['scan']['file']).read_bytes());self.assertEqual(scanned['Results'][0]['Vulnerabilities'],raw['Results'][0]['Vulnerabilities'])


class RealPlatformHeaders(unittest.TestCase):
    def test_actual_go_linux_elf_and_windows_pe_on_both_arches_are_distinguished_without_execution(self):
        go=shutil.which('go')
        if not go or not subprocess.check_output([go,'version']).decode().startswith('go version go1.27.4 '):self.skipTest('actual Go1.27.4 required')
        with tempfile.TemporaryDirectory()as folder:
            root=Path(folder);(root/'go.mod').write_text('module example.invalid/physical-fixture\n\ngo 1.27.4\n');(root/'main.go').write_text('package main\nfunc main(){}\n')
            for goos in('linux','windows'):
                for arch in('amd64','arm64'):
                    env={**os.environ,'GOOS':goos,'GOARCH':arch,'CGO_ENABLED':'0','GOTOOLCHAIN':'local','GOWORK':'off','GOFLAGS':''};binary=root/(goos+'-'+arch)
                    subprocess.run([go,'build','-o',str(binary),'.'],cwd=root,env=env,check=True,capture_output=True,timeout=180)
                    if goos=='linux'and arch=='amd64':subprocess.run([go,'vet','./...'],cwd=root,env=env,check=True,capture_output=True,timeout=180)
                    info=a.e.go_info(subprocess.check_output([go,'version','-m',binary],env=env).decode());physical=a.e.physical_binary(binary)
                    observed=a.e.linux_elf_platform(physical,info,arch,physical['sha256'])
                    if goos=='linux':self.assertEqual(observed['goarch'],arch)
                    else:
                        self.assertIsNone(observed);info['settings']['GOOS']='linux';self.assertIsNone(a.e.linux_elf_platform(physical,info,arch,physical['sha256']))


if __name__=='__main__':unittest.main()
