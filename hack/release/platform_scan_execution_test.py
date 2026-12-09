import gzip
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import platform_runtime_security as gate


def tar_bytes(files):
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode='w')as tf:
        for name,body in files.items():
            row=tarfile.TarInfo(name);row.size=len(body);row.mode=0o644;tf.addfile(row,io.BytesIO(body))
    return stream.getvalue()


class ExecutionTests(unittest.TestCase):
    def fixture(self,root,go=False):
        flat=tar_bytes({'lib/apk/db/installed':b'P:openssl\nV:3.3.7-r0\n',**({'run/api':b'\x7fELF\x02\x01'+b'UPX!'+b'packed-fixture'}if go else{})})
        layer=gzip.compress(flat,mtime=0);config=gate.evidence.canonical({'os':'linux','architecture':'amd64','rootfs':{'diff_ids':['sha256:'+gate.evidence.sha(flat)]}})
        archive=tar_bytes({'manifest.json':gate.evidence.canonical([{'Config':'config.json','Layers':['layer.tar.gz']}]),'config.json':config,'layer.tar.gz':layer})
        subject={'role':'rbd-api'if go else'rainbond-ui','architecture':'amd64','image':'docker.io/rainbond/fixture:v6.13.0-release@sha256:'+'a'*64,
            'config_digest':'sha256:'+gate.evidence.sha(config),'manifest':{'layers':[{'digest':'sha256:'+gate.evidence.sha(layer),'size':len(layer)}]}}
        work=root/'work';output=root/'proof';work.mkdir();output.mkdir();cache=root/'cache';(cache/'db').mkdir(parents=True)
        (cache/'db/trivy.db').write_bytes(b'fixed real-file DB fixture');(cache/'db/metadata.json').write_text('{"Version":2,"UpdatedAt":"2026-12-07T00:00:00Z"}')
        db=gate.tools_api.db_manifest(cache);calls=[]
        def command(args,env,**kwargs):
            calls.append([str(x)for x in args]);args=[str(x)for x in args]
            self.assertIn(args[0],('crane','upx','go'))
            if args[:2]==['crane','pull']:Path(args[3]).write_bytes(archive)
            elif args[:2]==['crane','export']:
                self.assertEqual(kwargs['stdin'].read(),archive);Path(args[3]).write_bytes(flat)
            elif args[0]=='upx':
                self.assertEqual(args[1],'-d');Path(args[2]).write_bytes(b'\x7fELF\x02\x01\xff Go buildinf:decoded-fixture')
            elif args[:3]==['go','version','-m']:
                return SimpleNamespace(returncode=0,stdout=b'fixture: go1.27.4\n\tbuild\tGOOS=linux\n\tbuild\tGOARCH=amd64\n')
            return SimpleNamespace(returncode=0,stdout=b'')
        def trivy(tools,env,cache,kind,target,output):
            raw={'SchemaVersion':2,'ArtifactType':'container_image'if kind=='image'else'filesystem','Metadata':{},
                'Results':[{'Class':'os-pkgs','Type':'alpine','Packages':[{'Name':'openssl','Version':'3.3.7-r0'}],'Vulnerabilities':[]}]}
            if kind=='image':raw['Metadata']={'ImageID':subject['config_digest'],'ImageConfig':{'os':'linux','architecture':'amd64'}}
            if Path(target).name.startswith('go-'):raw['Results']=[{'Type':'gobinary','Class':'lang-pkgs','Packages':[{'Name':'stdlib','Version':'v1.27.4'}],'Vulnerabilities':[]}]
            Path(output).write_bytes(gate.evidence.canonical(raw))
        return subject,work,output,cache,db,command,trivy,calls

    def run_scan(self,root,go=False,mutate=None):
        subject,work,out,cache,db,command,trivy,calls=self.fixture(root,go)
        def scanned(*args):
            trivy(*args)
            if mutate:mutate(args[-1],cache)
        with patch.object(gate.tools_api,'command',side_effect=command),patch.object(gate.tools_api,'trivy',side_effect=scanned),patch.object(gate.shutil,'disk_usage',return_value=SimpleNamespace(free=20*1024**3)):
            result=gate.scan_subject(subject,work,out,{'crane':'crane','go':'go','upx':'upx','trivy':'trivy'},{},cache,db)
        return result,calls

    def test_downloaded_config_layers_merged_rootfs_and_raw_reports_are_bound(self):
        with tempfile.TemporaryDirectory()as d:
            result,calls=self.run_scan(Path(d));self.assertTrue(result['ready']);self.assertEqual(len(result['OS_databases']),1)
            self.assertTrue(result['archive_sha256']);self.assertTrue(result['merged_tree_sha256'])
            self.assertEqual([row[:2]for row in calls],[['crane','pull'],['crane','export']])

    def test_upx_is_decoded_as_data_and_go_coverage_is_required(self):
        with tempfile.TemporaryDirectory()as d:
            result,calls=self.run_scan(Path(d),go=True);row=result['go_binaries'][0]
            self.assertTrue(row['upx']);self.assertNotEqual(row['original_sha256'],row['unpacked_sha256']);self.assertEqual(row['buildinfo']['version'],'1.27.4')
            self.assertTrue(any(call[:2]==['upx','-d']for call in calls));self.assertTrue(all(call[0]in('crane','upx','go')for call in calls))
        def missing(path,cache):
            if path.name.startswith('go-'):
                value=json.loads(path.read_text());value['Results'][0]['Packages']=[];path.write_text(json.dumps(value))
        with tempfile.TemporaryDirectory()as d,self.assertRaises(ValueError):self.run_scan(Path(d),go=True,mutate=missing)

    def test_downloaded_archive_wrong_config_or_layer_is_rejected(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);subject,_,_,_,_,command,_,_=self.fixture(root);archive=root/'image.tar'
            command(['crane','pull',subject['image'],archive],{})
            bad=__import__('copy').deepcopy(subject);bad['config_digest']='sha256:'+'f'*64
            with self.assertRaises(ValueError):gate.verify_archive(archive,bad)
            bad=__import__('copy').deepcopy(subject);bad['manifest']['layers'][0]['digest']='sha256:'+'f'*64
            with self.assertRaises(ValueError):gate.verify_archive(archive,bad)

    def test_db_drift_and_private_raw_output_fail_without_exporting_source(self):
        def drift(path,cache):(cache/'db/trivy.db').write_bytes(b'changed DB')
        with tempfile.TemporaryDirectory()as d,self.assertRaises(ValueError):self.run_scan(Path(d),mutate=drift)
        def private(path,cache):
            value=json.loads(path.read_text());value['CodeLines']=['private fixture source'];path.write_text(json.dumps(value))
        with tempfile.TemporaryDirectory()as d,self.assertRaises(ValueError):self.run_scan(Path(d),mutate=private)

    def test_actual_os_database_with_two_empty_trivy_reports_is_rejected(self):
        def empty(path,cache):
            value=json.loads(path.read_text());value['Results']=[];path.write_text(json.dumps(value))
        with tempfile.TemporaryDirectory()as d:
            result,_=self.run_scan(Path(d),mutate=empty);self.assertFalse(result['ready']);self.assertIn('physical_OS_scanner_coverage_missing',result['issues'])

    def test_high_is_retained_as_unassessed_blocking_record(self):
        def high(path,cache):
            value=json.loads(path.read_text());value['Results'][0]['Vulnerabilities']=[{'Severity':'HIGH','VulnerabilityID':'CVE-fixture','PkgName':'openssl','InstalledVersion':'3.3.2-r0'}];path.write_text(json.dumps(value))
        with tempfile.TemporaryDirectory()as d:
            result,_=self.run_scan(Path(d),mutate=high);self.assertFalse(result['ready']);self.assertTrue(result['issues'])


if __name__=='__main__':unittest.main()
