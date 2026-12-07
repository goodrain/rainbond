import copy
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import platform_scan_evidence as e


def archive(entries):
    result=io.BytesIO()
    with tarfile.open(fileobj=result,mode='w')as stream:
        for name,kind,mode,uid,gid,payload in entries:
            member=tarfile.TarInfo(name);member.mode=mode;member.uid=uid;member.gid=gid
            if kind=='file':member.size=len(payload);stream.addfile(member,io.BytesIO(payload))
            else:
                member.type={'directory':tarfile.DIRTYPE,'symlink':tarfile.SYMTYPE,'hardlink':tarfile.LNKTYPE}[kind]
                if kind!='directory':member.linkname=payload
                stream.addfile(member)
    return result.getvalue()


class ArchiveMetadataTests(unittest.TestCase):
    def entries(self):
        return [('.', 'directory',0o1777,12,34,b''),('usr/bin/mount','file',0o4755,0,0,b'non-executable fixture data'),
            ('namespace','file',0o2755,123,456,b'other fixture data'),('sticky','directory',0o1777,12,34,b''),
            ('link','symlink',0o777,45,67,'/usr/bin/mount'),('hard','hardlink',0o4755,0,0,'usr/bin/mount')]

    def materialized(self,root):
        path=root/'root.tar';path.write_bytes(archive(self.entries()));return path,e.materialize(path,root/'rootfs')

    # capability_id: rainbond.release.original-rootfs-permission-metadata
    def test_original_suid_uid_gid_and_link_targets_survive_while_host_never_chowns_or_gains_special_bits(self):
        chmod=os.chmod
        def guarded_chmod(path,mode,*args,**kwargs):
            self.assertEqual(mode&0o7000,0,'test refuses to create a host file with special bits')
            return chmod(path,mode,*args,**kwargs)
        with tempfile.TemporaryDirectory()as folder:
            root=Path(folder);owner=root.stat().st_uid
            with patch.object(os,'chmod',side_effect=guarded_chmod),patch.object(os,'chown',side_effect=AssertionError('archive ownership must never be applied'))as chown,patch.object(os,'geteuid',return_value=0):
                path,result=self.materialized(root)
            chown.assert_not_called();rows={r['path']:r for r in result['archive_metadata_entries']}
            self.assertEqual((rows['usr/bin/mount']['archive_mode'],rows['usr/bin/mount']['uid'],rows['usr/bin/mount']['gid']),('4755',0,0))
            self.assertEqual((rows['namespace']['archive_mode'],rows['namespace']['uid'],rows['namespace']['gid']),('2755',123,456))
            self.assertEqual(rows['link']['link_target'],'/usr/bin/mount');self.assertEqual(rows['link']['type'],'symlink');self.assertEqual(rows['hard']['type'],'hardlink')
            self.assertEqual(rows['.']['archive_mode'],'1777')
            for name in('usr/bin/mount','namespace','sticky','hard'):
                value=(root/'rootfs'/name).stat();self.assertEqual(stat.S_IMODE(value.st_mode)&0o7000,0);self.assertEqual(value.st_uid,owner)
            self.assertEqual((root/'rootfs/link').read_bytes(),b'non-executable fixture data')

    def test_internal_chmod_fallback_strips_special_bits_too(self):
        with tempfile.TemporaryDirectory()as folder:
            path=Path(folder)/'data';path.write_bytes(b'fixture');member=tarfile.TarInfo('data');member.mode=0o6755
            chmod=os.chmod
            def guarded(path,mode,*args,**kwargs):self.assertEqual(mode&0o7000,0);return chmod(path,mode,*args,**kwargs)
            empty=Path(folder)/'empty.tar';empty.write_bytes(archive([]))
            with e.DataOnlyTar.open(empty,'r:')as stream,patch.object(os,'chmod',side_effect=guarded):stream.chmod(member,path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode),0o755)

    def test_original_headers_do_not_change_the_existing_content_tree_digest(self):
        with tempfile.TemporaryDirectory()as folder:
            _,result=self.materialized(Path(folder));legacy=[]
            for name,kind,mode,uid,gid,payload in self.entries():
                if name=='.':continue
                row={'path':name,'mode':mode&0o777,'type':'link'if kind in('symlink','hardlink')else kind}
                if kind=='file':row.update(sha256=e.sha(payload),bytes=len(payload))
                elif kind in('symlink','hardlink'):row['target']=payload
                legacy.append(row)
            self.assertEqual(result['tree_sha256'],e.sha(e.canonical(sorted(legacy,key=lambda x:x['path']))))

    def metadata(self,root):
        path,inventory=self.materialized(root);subject={'role':'rainbond','architecture':'amd64','config_digest':'sha256:'+'a'*64}
        value={'schema_version':1,'kind':'rainbond-original-rootfs-tar-metadata','subject':subject,'merged_tar_sha256':e.file_sha(path),
            'merged_tree_sha256':inventory['tree_sha256'],'entries':inventory['archive_metadata_entries'],'entries_sha256':e.sha(e.canonical(inventory['archive_metadata_entries']))}
        return subject,inventory,value

    def test_metadata_binds_original_archive_subject_tree_and_complete_header_set(self):
        with tempfile.TemporaryDirectory()as folder:
            subject,inventory,value=self.metadata(Path(folder))
            self.assertTrue(e.verify_archive_metadata(value,subject,value['merged_tar_sha256'],inventory['tree_sha256'],inventory['file_count']))
            for change in('subject','archive','metadata-digest','entry','link-target','owner-type'):
                with self.subTest(change=change):
                    bad=copy.deepcopy(value)
                    if change=='subject':bad['subject']['architecture']='arm64'
                    elif change=='archive':bad['merged_tar_sha256']='f'*64
                    elif change=='metadata-digest':bad['entries'][1]['uid']=99
                    elif change=='entry':bad['entries'].pop();bad['entries_sha256']=e.sha(e.canonical(bad['entries']))
                    elif change=='link-target':next(r for r in bad['entries']if r['type']=='symlink')['link_target']='/other';bad['entries_sha256']=e.sha(e.canonical(bad['entries']))
                    else:bad['entries'][0]['uid']='0';bad['entries_sha256']=e.sha(e.canonical(bad['entries']))
                    with self.assertRaises(ValueError):e.verify_archive_metadata(bad,subject,value['merged_tar_sha256'],inventory['tree_sha256'],inventory['file_count'])

    def test_scan_preserves_raw_high_and_does_not_treat_metadata_as_an_OS_assessment(self):
        from platform_scan_execution_test import ExecutionTests
        def high(path,cache):
            value=json.loads(path.read_text());value['Results'][0]['Vulnerabilities']=[{'Severity':'HIGH','VulnerabilityID':'CVE-OS-unassessed','PkgName':'openssl','InstalledVersion':'3.3.7-r0'}];path.write_bytes(e.canonical(value))
        with tempfile.TemporaryDirectory()as folder:
            result,_=ExecutionTests().run_scan(Path(folder),mutate=high);self.assertFalse(result['ready']);self.assertEqual(result['not_affected'],[])
            ref=result['archive_metadata'];value=json.loads(Path(ref['file']).read_bytes());self.assertEqual(value['merged_tar_sha256'],result['merged_tar_sha256'])
            for raw in result['raw'].values():self.assertIn('CVE-OS-unassessed',Path(raw['file']).read_text())

    def test_publication_checks_optional_metadata_without_changing_legacy_proof_contract(self):
        import platform_runtime_security as gate
        from platform_runtime_security_test import PlatformSecurityTests
        proof,_,value,raws=PlatformSecurityTests().fixture();self.assertTrue(gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__))
        with tempfile.TemporaryDirectory()as folder:
            _,inventory,metadata=self.metadata(Path(folder));row=value['subjects'][0];metadata['subject']=row['subject']
            row.update(merged_tar_sha256=metadata['merged_tar_sha256'],merged_tree_sha256=inventory['tree_sha256'],physical_file_count=inventory['file_count'])
            body=e.canonical(metadata);raws['archive-metadata.json']=body;row['archive_metadata']={'file':'archive-metadata.json','sha256':e.sha(body),'size':len(body)}
            self.assertTrue(gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__))
            for change in('bytes','subject','tar'):
                bad=copy.deepcopy(value);files=copy.deepcopy(raws);entry=bad['subjects'][0]
                if change=='bytes':files['archive-metadata.json']=b'{}'
                else:
                    altered=copy.deepcopy(metadata)
                    if change=='subject':altered['subject']['architecture']='invalid'
                    else:altered['merged_tar_sha256']='0'*64
                    data=e.canonical(altered);files['archive-metadata.json']=data;entry['archive_metadata'].update(sha256=e.sha(data),size=len(data))
                with self.assertRaises(ValueError):gate.validate(bad,proof,{'file_sha256':'f'*64},files.__getitem__)


if __name__=='__main__':unittest.main()
