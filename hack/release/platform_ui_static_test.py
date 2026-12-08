"""Scratch UI is a positively identified asset carrier, never an empty-scan waiver."""
import copy
import base64
import bz2
import gzip
import io
import json
import lzma
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import platform_scan_evidence as e
import platform_ui_static as ui


class StaticUITests(unittest.TestCase):
    def fixture(self, arch='amd64', omitted=True):
        config={'os':'linux','architecture':arch,'rootfs':{'type':'layers','diff_ids':['sha256:'+'b'*64]},
                'config':{'Env':['PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'],'WorkingDir':'/',
                          'Labels':{'org.opencontainers.image.revision':'a'*40}}}
        body=e.canonical(config);digest='sha256:'+e.sha(body)
        subject={'role':'rainbond-ui','architecture':arch,'source_commit':'a'*40,'config_digest':digest,
                 'native_digest':'sha256:'+'c'*64,'image':'docker.io/rainbond/rainbond-ui:test@sha256:'+'c'*64,
                 'manifest':{'schemaVersion':2,'config':{'digest':digest,'size':len(body)},'layers':[{'digest':'sha256:'+'d'*64,'size':99}]}}
        producer={'repository':'goodrain/rainbond','run_id':500,'attempt':1,'source_sha':'e'*40,'workflow_path':'.github/workflows/release.yml'}
        part={'kind':'rainbond-platform-native-part','producer':producer,'role':'rainbond-ui','architecture':arch,
              'component':'ui','source_repository':'goodrain/rainbond-ui','source_commit':'a'*40,
              'checkout':{'kind':'git','repository':'https://github.com/goodrain/rainbond-ui','commit':'a'*40},
              'actual_dockerfile_sha256':ui.RECIPE_SHA256,'original_dockerfile_sha256':ui.RECIPE_SHA256}
        files={'dist/index.html':b'<html></html>','dist/umi.js':b'(()=>{})();'}
        entries=[{'path':'dist','type':'directory','archive_mode':'0755','uid':0,'gid':0}]
        headers=[]
        for name,data in files.items():
            entries.append({'path':name,'type':'file','archive_mode':'0644','uid':0,'gid':0,'bytes':len(data),'sha256':e.sha(data)})
            headers.append({'path':name,'sha256':e.sha(data),'bytes':len(data),'header_hex':data[:512].hex()})
        inventory={'schema_version':1,'kind':'rainbond-ui-static-files','subject':subject,'files':headers}
        reports={};executions={}
        for kind in ['image','physical-rootfs']:
            target='/scan/image.tar'if kind=='image'else'/scan/rootfs'
            raw={'SchemaVersion':2,'Trivy':{'Version':'0.77.0'},'ReportID':'00000000-0000-4000-8000-000000000001',
                 'CreatedAt':'2026-12-08T00:00:00Z','ArtifactType':'container_image'if kind=='image'else'filesystem','ArtifactName':target}
            if kind=='image':raw.update(ArtifactID='sha256:'+'f'*64,Metadata={'ImageID':digest,'ImageConfig':config})
            if not omitted:raw['Results']=[]
            reports[kind]=e.canonical(raw)
            executions[kind]={'exit_code':0,'scanner_version':'0.77.0','target':target,'native_digest':subject['native_digest'],
                'config_digest':digest,'raw_sha256':e.sha(reports[kind]),'input_sha256':'1'*64 if kind=='image'else'2'*64}
        return subject,part,producer,body,entries,inventory,reports,executions

    def verify(self, fixture):
        return ui.verify(*fixture,archive_sha256='1'*64,merged_tar_sha256='2'*64)

    def test_both_native_architectures_accept_only_bound_successful_static_scans(self):
        for arch in ['amd64','arm64']:
            for omitted in [True,False]:
                with self.subTest(arch=arch,omitted=omitted):self.assertTrue(self.verify(self.fixture(arch,omitted)))

    def test_missing_report_and_scanner_failure_never_mean_zero_vulnerabilities(self):
        for mutate in [lambda f:f[6].update(image=b'{}'),lambda f:f[6].update(image=b'{'),
                       lambda f:f[6].pop('physical-rootfs'),lambda f:f[7]['image'].update(exit_code=1),
                       lambda f:f[7]['image'].pop('exit_code'),lambda f:f[7]['image'].update(raw_sha256='0'*64),
                       lambda f:f[7]['image'].update(input_sha256='0'*64)]:
            f=self.fixture();mutate(f)
            with self.subTest(mutate=mutate),self.assertRaises((ValueError,KeyError)):self.verify(f)

    def test_native_config_source_and_recipe_identity_must_match(self):
        for mutate in [lambda f:f[0].update(role='rbd-api'),lambda f:f[0].update(config_digest='sha256:'+'0'*64),
                       lambda f:f[0].update(native_digest='sha256:'+'0'*64),lambda f:f[0]['manifest']['config'].update(size=1),
                       lambda f:f[1]['checkout'].update(commit='0'*40),lambda f:f[1].update(architecture='arm64'),
                       lambda f:f[1].update(source_commit='0'*40),lambda f:f[1].update(source_repository='goodrain/rainbond'),
                       lambda f:f[1].update(actual_dockerfile_sha256='0'*64),lambda f:f[1].update(original_dockerfile_sha256='0'*64),
                       lambda f:f[1].update(producer={}),lambda f:f[7]['image'].update(config_digest='sha256:'+'0'*64)]:
            f=self.fixture();mutate(f)
            with self.subTest(mutate=mutate),self.assertRaises(ValueError):self.verify(f)

    def test_high_critical_unknown_packages_eosl_and_malformed_results_fail(self):
        for kind in ['image','physical-rootfs']:
            for value in [None,{},[{'Vulnerabilities':[{'Severity':'HIGH','VulnerabilityID':'CVE-fixture'}]}],
                          [{'Vulnerabilities':[{'Severity':'CRITICAL'}]}],[{'Vulnerabilities':[{'Severity':'UNKNOWN'}]}],
                          [{'Packages':[{'Name':'openssl','Version':'1'}]}]]:
                f=self.fixture();raw=json.loads(f[6][kind]);raw['Results']=value;f[6][kind]=e.canonical(raw);f[7][kind]['raw_sha256']=e.sha(f[6][kind])
                with self.subTest(kind=kind,value=value),self.assertRaises(ValueError):self.verify(f)
        for changes in [{'Metadata':{'OS':{'EOSL':True}}},{'Trivy':{}},{'SchemaVersion':1},{'ArtifactName':'another-image'},
                        {'ArtifactType':'repository'},{'Error':'scan incomplete'},{'Metadata':{}},{'CreatedAt':''}]:
            f=self.fixture();raw=json.loads(f[6]['image']);raw.update(changes);f[6]['image']=e.canonical(raw);f[7]['image']['raw_sha256']=e.sha(f[6]['image'])
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.verify(f)

    def test_os_executables_links_other_paths_and_incomplete_inventory_fail(self):
        for mutate in [lambda f:f[4][1].update(path='bin/sh'),lambda f:f[4][1].update(archive_mode='0755'),
                       lambda f:f[4][1].update(type='symlink'),lambda f:f[4][1].update(archive_mode='4644'),
                       lambda f:f[5]['files'].pop(),lambda f:f[5]['files'].clear(),
                       lambda f:f[5]['files'][0].update(header_hex=b'\x7fELF'.hex()),
                       lambda f:f[5]['files'][0].update(header_hex=b'#!/bin/s'.hex()),
                       lambda f:f[5]['files'][0].update(header_hex=b'MZ'.hex()),
                       lambda f:f[5]['files'][0].update(sha256='0'*64),
                       lambda f:f[4][1].update(path='dist/node_modules/a.js'),
                       lambda f:f[4][1].update(path='dist/evil.so')]:
            f=self.fixture();mutate(f)
            with self.subTest(mutate=mutate),self.assertRaises(ValueError):self.verify(f)

    def test_runtime_configuration_and_extra_layers_fail_even_with_recomputed_config_hash(self):
        for field,value in [('Cmd',['sh']),('Entrypoint',['node']),('Env',['X=1']),('Volumes',{'/x':{}}),('WorkingDir','/app')]:
            f=self.fixture();config=json.loads(f[3]);config['config'][field]=value;body=e.canonical(config)
            f=list(f);f[3]=body;f[0]['config_digest']='sha256:'+e.sha(body);f[0]['manifest']['config'].update(digest=f[0]['config_digest'],size=len(body))
            with self.subTest(field=field),self.assertRaises(ValueError):self.verify(f)
        f=self.fixture();f[0]['manifest']['layers'].append(copy.deepcopy(f[0]['manifest']['layers'][0]))
        with self.assertRaises(ValueError):self.verify(f)


class StaticUIIntegrationTests(unittest.TestCase):
    def collect(self,root,arch='amd64',mutate=None,extra_files=None):
        import platform_runtime_security as gate
        f=list(StaticUITests().fixture(arch));subject,part,producer=f[:3]
        def tar(rows):
            stream=io.BytesIO()
            with tarfile.open(fileobj=stream,mode='w')as tf:
                for name,data in rows.items():
                    member=tarfile.TarInfo(name);member.mode=0o755 if data is None else 0o644
                    if data is None:member.type=tarfile.DIRTYPE;tf.addfile(member)
                    else:member.size=len(data);tf.addfile(member,io.BytesIO(data))
            return stream.getvalue()
        flat=tar({'dist':None,'dist/index.html':b'<html></html>','dist/umi.js':b'(()=>{})();',**(extra_files or{})})
        layer=gzip.compress(flat,mtime=0);config=json.loads(f[3]);config['rootfs']['diff_ids']=['sha256:'+e.sha(flat)];config_body=e.canonical(config)
        subject['config_digest']='sha256:'+e.sha(config_body);subject['manifest']['config']={'digest':subject['config_digest'],'size':len(config_body)}
        subject['manifest']['layers']=[{'digest':'sha256:'+e.sha(layer),'size':len(layer)}]
        subject['native_digest']='sha256:'+e.sha(e.canonical(subject['manifest']))
        subject['image']=subject['image'].rsplit('@',1)[0]+'@'+subject['native_digest']
        archive=tar({'manifest.json':e.canonical([{'Config':'config.json','Layers':['layer.tar.gz']}]),'config.json':config_body,'layer.tar.gz':layer})
        work=root/'work';out=root/'proof';work.mkdir(parents=True);out.mkdir();cache=root/'cache';(cache/'db').mkdir(parents=True)
        (cache/'db/trivy.db').write_bytes(b'fixed DB fixture');(cache/'db/metadata.json').write_bytes(b'{"Version":2,"UpdatedAt":"2026-12-08T00:00:00Z"}')
        db=gate.tools_api.db_manifest(cache);calls=[]
        def command(args,env,**kwargs):
            args=[str(x)for x in args];calls.append(args[:2])
            if args[:2]==['crane','pull']:Path(args[3]).write_bytes(archive)
            elif args[:2]==['crane','export']:
                self.assertEqual(kwargs['stdin'].read(),archive);Path(args[3]).write_bytes(flat)
            else:self.fail('unexpected candidate execution')
            return SimpleNamespace(returncode=0)
        def scan(tools,env,cache,kind,target,output):
            key='image'if kind=='image'else'physical-rootfs';value=json.loads(f[6][key]);value['ArtifactName']=str(target)
            if kind=='image':value['Metadata']={'ImageID':subject['config_digest'],'ImageConfig':config}
            if mutate:mutate(value)
            Path(output).write_bytes(e.canonical(value));return SimpleNamespace(returncode=0)
        with patch.object(gate.tools_api,'command',side_effect=command),patch.object(gate.tools_api,'trivy',side_effect=scan),patch.object(gate.shutil,'disk_usage',return_value=SimpleNamespace(free=20*1024**3)):
            row=gate.scan_subject(subject,work,out,{'crane':'crane'},{},cache,db,ui_native=(part,producer))
        self.assertEqual(calls,[['crane','pull'],['crane','export']])
        return row,part,producer

    def normal(self,root):
        import platform_runtime_security as gate
        from platform_runtime_security_test import PlatformSecurityTests
        proof,reader,value,raws=PlatformSecurityTests().fixture();native={};proof['native_parts']={}
        for arch in ['amd64','arm64']:
            row,part,_=self.collect(root/arch,arch);part['producer']=proof['producer'];subject=row['subject']
            key='rainbond-ui/'+arch;part_body=e.canonical(part);ref={'file':key,'sha256':e.sha(part_body),'size':len(part_body)}
            native[ref['sha256']]=part_body;proof['native_parts'][key]=ref
            proof['images']['rainbond-ui']['children'][arch]=subject['image'];proof['images']['rainbond-ui']['configs'][arch]=subject['config_digest']
            for i,existing in enumerate(value['subjects']):
                if existing['subject']['role']=='rainbond-ui'and existing['subject']['architecture']==arch:value['subjects'][i]=row
            for ref in [*row['raw'].values(),row['archive_metadata'],row['static_ui']['config'],row['static_ui']['inventory']]:raws[ref['file']]=Path(ref['file']).read_bytes()
        return proof,value,raws,native

    def test_real_collection_keeps_omitted_results_and_publication_rechecks_bound_evidence(self):
        import platform_runtime_security as gate
        with tempfile.TemporaryDirectory()as d:
            proof,value,raws,native=self.normal(Path(d))
            self.assertTrue(gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__,lambda ref:native[ref['sha256']]))
            row=next(r for r in value['subjects']if'static_ui'in r)
            self.assertNotIn('Results',json.loads(raws[row['raw']['image']['file']]))
            with self.assertRaises(ValueError):gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__)

    def test_rehashed_missing_inventory_or_wrong_image_high_and_nonzero_exit_still_fail(self):
        import platform_runtime_security as gate
        with tempfile.TemporaryDirectory()as d:
            proof,original,original_raws,native=self.normal(Path(d))
            for mutation in ['erase-files','wrong-image','high','scanner-failed','erase-static-marker','changed-config','wrong-native-source']:
                value=copy.deepcopy(original);raws=copy.deepcopy(original_raws);p=copy.deepcopy(proof);n=copy.deepcopy(native)
                row=next(r for r in value['subjects']if'static_ui'in r);static=row['static_ui']
                def rewrite(ref,change):
                    raw=json.loads(raws[ref['file']]);change(raw);body=e.canonical(raw);raws[ref['file']]=body;ref.update(size=len(body),sha256=e.sha(body));return ref['sha256']
                if mutation=='erase-files':rewrite(static['inventory'],lambda v:v['files'].clear())
                if mutation in('wrong-image','high'):
                    digest=rewrite(row['raw']['image'],lambda v:v['Metadata'].update(ImageID='sha256:'+'0'*64)if mutation=='wrong-image'else v.update(Results=[{'Vulnerabilities':[{'Severity':'HIGH'}]}]))
                    static['executions']['image']['raw_sha256']=digest
                if mutation=='scanner-failed':static['executions']['image']['exit_code']=1
                if mutation=='erase-static-marker':row.pop('static_ui')
                if mutation=='changed-config':rewrite(static['config'],lambda v:v['config'].update(Cmd=['sh']))
                if mutation=='wrong-native-source':
                    ref=p['native_parts']['rainbond-ui/'+row['subject']['architecture']];part=json.loads(n[ref['sha256']]);part['checkout']['commit']='0'*40;body=e.canonical(part);ref.update(sha256=e.sha(body),size=len(body));n[ref['sha256']]=body
                with self.subTest(mutation=mutation),self.assertRaises(ValueError):gate.validate(value,p,{'file_sha256':'f'*64},raws.__getitem__,lambda ref:n[ref['sha256']])

    def test_success_exit_with_truncated_or_high_report_cannot_create_ready_receipt(self):
        for mutate in [lambda v:v.clear(),lambda v:v.update(Results=[{'Vulnerabilities':[{'Severity':'CRITICAL'}]}])]:
            with tempfile.TemporaryDirectory()as d,self.assertRaises(ValueError):self.collect(Path(d),mutate=mutate)


class StaticUIArchiveTests(unittest.TestCase):
    @staticmethod
    def packed(kind):
        payload=b'{"name":"fixture-package","version":"1.0.0"}\n'
        if kind=='gzip':return gzip.compress(payload,mtime=0)
        if kind=='xz':return lzma.compress(payload,format=lzma.FORMAT_XZ)
        if kind=='bzip2':return bz2.compress(payload)
        stream=io.BytesIO()
        if kind=='zip':
            with zipfile.ZipFile(stream,'w',zipfile.ZIP_DEFLATED)as archive:archive.writestr('package.json',payload)
        else:
            with tarfile.open(fileobj=stream,mode='w',format=tarfile.USTAR_FORMAT)as archive:
                row=tarfile.TarInfo('package.json');row.size=len(payload);archive.addfile(row,io.BytesIO(payload))
        return stream.getvalue()

    def test_real_gzip_zip_renamed_as_js_json_png_are_rejected_after_real_collection(self):
        for kind in ['gzip','zip']:
            for suffix in ['js','json','png']:
                for arch in ['amd64','arm64']:
                    with self.subTest(kind=kind,suffix=suffix,arch=arch),tempfile.TemporaryDirectory()as d:
                        with self.assertRaisesRegex(ValueError,'archive|packed'):
                            StaticUIIntegrationTests().collect(Path(d),arch,extra_files={'dist/x.'+suffix:self.packed(kind)})

    def test_real_xz_and_tar_at_offset257_are_rejected_after_real_collection(self):
        for kind in ['xz','tar','bzip2']:
            body=self.packed(kind)
            if kind=='tar':self.assertEqual(body[257:262],b'ustar')
            with self.subTest(kind=kind),tempfile.TemporaryDirectory()as d:
                with self.assertRaisesRegex(ValueError,'archive|packed'):
                    StaticUIIntegrationTests().collect(Path(d),extra_files={'dist/x.js':body})

    def test_v7_tar_without_ustar_signature_still_fails_full_collection(self):
        body=bytearray(self.packed('tar'));body[257:265]=b'\x00'*8;body[148:156]=b' '*8
        body[148:156]=('%06o\x00 '%sum(body[:512])).encode();body=bytes(body)
        with tarfile.open(fileobj=io.BytesIO(body))as archive:self.assertEqual(archive.getnames(),['package.json'])
        with tempfile.TemporaryDirectory()as d,self.assertRaisesRegex(ValueError,'archive|packed'):
            StaticUIIntegrationTests().collect(Path(d),extra_files={'dist/x.json':body})

    def test_other_packed_format_signatures_fail_even_with_static_suffix(self):
        signatures=[b'7z\xbc\xaf\x27\x1c',b'Rar!\x1a\x07\x00',b'Rar!\x1a\x07\x01\x00',b'PK\x05\x06',
                    b'\x28\xb5\x2f\xfd',b'\x04\x22\x4d\x18',b'!<arch>\n',b'MSCF',b'\xed\xab\xee\xdb',b'070701']
        for magic in signatures:
            with self.subTest(magic=magic.hex()),tempfile.TemporaryDirectory()as d,self.assertRaisesRegex(ValueError,'archive|packed'):
                StaticUIIntegrationTests().collect(Path(d),extra_files={'dist/x.png':magic+b'\x00'*512})

    def test_png_font_headers_and_ustar_text_inside_static_data_remain_accepted(self):
        png=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6hQAAAABJRU5ErkJggg==')
        font_payload=b'\x00'*253+b'ustar'+b'PK\x03\x04'+b'\x1f\x8b'+b'\x00'*300
        files={'dist/image.png':png,'dist/font.woff':b'wOFF'+font_payload,'dist/font.woff2':b'wOF2'+font_payload,
               'dist/data.json':b' '*257+b'ustar'+b' '*300,'dist/source.js':b'BZh3selector;'}
        with tempfile.TemporaryDirectory()as d:
            row,_,_=StaticUIIntegrationTests().collect(Path(d),extra_files=files);self.assertTrue(row['ready'])
            inventory=json.loads(Path(row['static_ui']['inventory']['file']).read_bytes())
            for file in inventory['files']:self.assertEqual(len(bytes.fromhex(file['header_hex'])),min(512,file['bytes']))

    def test_publication_rejects_legacy_eight_byte_header_after_ref_hash_is_recomputed(self):
        import platform_runtime_security as gate
        with tempfile.TemporaryDirectory()as d:
            proof,value,raws,native=StaticUIIntegrationTests().normal(Path(d));row=next(r for r in value['subjects']if'static_ui'in r)
            ref=row['static_ui']['inventory'];inventory=json.loads(raws[ref['file']])
            for file in inventory['files']:file['header_hex']=file['header_hex'][:16]
            body=e.canonical(inventory);raws[ref['file']]=body;ref.update(size=len(body),sha256=e.sha(body))
            with self.assertRaisesRegex(ValueError,'truncated physical header'):
                gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__,lambda r:native[r['sha256']])


if __name__=='__main__':unittest.main()
