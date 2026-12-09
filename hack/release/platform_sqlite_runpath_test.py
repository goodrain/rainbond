"""Fixed SQLite prefix only; original native directory/loader evidence is mandatory."""
import copy
import json
from pathlib import Path
import unittest

import platform_console_security as console


LINE='0x000000000000001d (RUNPATH) Library runpath: [/usr/local/lib]'


class SQLiteRunpathTests(unittest.TestCase):
    def complete(self):
        from platform_console_security_test import ConsoleEvidenceTests,SUBJECT
        helper=ConsoleEvidenceTests();helper.setUp();self.addCleanup(helper.doCleanups)
        scope,metadata,native,raw=helper.complete_sqlite_receipt()
        record=native['build_records']['sqlite'];installed=scope['installer_provenance']['sqlite']['value']
        for row in scope['all_ELF_files']:
            if row['sha256']in(record['build']['shared_library_sha256'],record['build']['cli_sha256']):row['readelf_metadata'].append(LINE)
        rows={r['path']:r for r in scope['complete_rootfs_inventory']}
        chain={}
        for path in('/','/usr','/usr/local','/usr/local/lib'):
            original=rows[path.lstrip('/')or'.']['export']
            chain[path]={'source':'final-native-readonly-lstat','kind':'directory','resolved_path':path,
                         **{k:original[k]for k in('mode','uid','gid')}}
        for name in('global','venv'):native['runtime']['sqlite'][name]['directory_chain']=copy.deepcopy(chain)
        native['physical']['scope']=copy.deepcopy(scope)
        return SUBJECT,scope,metadata,native,raw,record,installed

    # capability_id: rainbond.release.console-sqlite-protected-runpath
    def test_complete_original_native_prefix_and_loader_evidence_qualifies_sqlite_only(self):
        subject,scope,metadata,native,raw,record,installed=self.complete()
        console.source_inputs('sqlite',record,installed,scope,'arm64',native['runtime']['sqlite']['global'])
        result=console.inspect_candidate(subject,scope,metadata,[(raw,'f'*64)],native)
        self.assertEqual(result['decisions'][0]['decision'],'source_fixed',result['missing_or_unreviewed'])
        path='usr/local/lib/'+record['build']['library_filename']
        with self.assertRaises(ValueError):console.payload(scope,path,record['build']['shared_library_sha256'],'arm64')

    def test_rpath_other_runpath_relative_origin_empty_and_extra_tags_reject(self):
        _,scope,_,native,_,record,installed=self.complete()
        path='usr/local/lib/'+record['build']['library_filename']
        cases=[['0x (RPATH) Library rpath: [/usr/local/lib]'],['0x (RUNPATH) Library runpath: [$ORIGIN]'],
               ['0x (RUNPATH) Library runpath: [usr/local/lib]'],['0x (RUNPATH) Library runpath: []'],
               ['0x (RUNPATH) Library runpath: [/usr/local/lib:]'],['0x (RUNPATH) Library runpath: [/usr/local/lib:/tmp]'],
               [LINE,LINE],['unparsed RUNPATH metadata']]
        for lines in cases:
            value=copy.deepcopy(scope);next(r for r in value['all_ELF_files']if r['path']==path)['readelf_metadata']=lines
            with self.subTest(lines=lines),self.assertRaises(ValueError):
                console.source_inputs('sqlite',record,installed,value,'arm64',native['runtime']['sqlite']['global'])

    def test_each_parent_owner_mode_and_symlink_or_missing_export_rejects(self):
        _,scope,_,native,_,record,installed=self.complete()
        for path in('/','/usr','/usr/local','/usr/local/lib'):
            for key,bad in [('uid',123),('gid',123),('mode',0o775),('kind','symlink'),('resolved_path','/tmp/escape')]:
                loader=copy.deepcopy(native['runtime']['sqlite']['global']);loader['directory_chain'][path][key]=bad
                with self.subTest(path=path,key=key),self.assertRaises(ValueError):console.source_inputs('sqlite',record,installed,scope,'arm64',loader)
        changed=copy.deepcopy(scope);changed['complete_rootfs_inventory']=[r for r in changed['complete_rootfs_inventory']if r['path']!='usr/local']
        with self.assertRaises(ValueError):console.source_inputs('sqlite',record,installed,changed,'arm64',native['runtime']['sqlite']['global'])

    def test_changed_provider_alias_or_actual_loader_rejects(self):
        _,scope,_,native,_,record,installed=self.complete()
        loader=copy.deepcopy(native['runtime']['sqlite']['global']);loader['fresh_actual_image_loaded_libraries'][0]['sha256']='0'*64
        with self.assertRaises(ValueError):console.source_inputs('sqlite',record,installed,scope,'arm64',loader)
        altered=copy.deepcopy(scope);alias=next(r for r in altered['complete_rootfs_inventory']if r['path']=='usr/local/lib/libsqlite3.so.0');alias['resolved_path']='tmp/escape'
        with self.assertRaises(ValueError):console.source_inputs('sqlite',record,installed,altered,'arm64',native['runtime']['sqlite']['global'])
        duplicate=copy.deepcopy(scope);provider=copy.deepcopy(next(r for r in duplicate['all_ELF_files']if r['path']=='usr/local/lib/'+record['build']['library_filename']))
        provider['path']='usr/local/lib/libsqlite3.so.extra';duplicate['all_ELF_files'].append(provider)
        with self.assertRaises(ValueError):console.source_inputs('sqlite',record,installed,duplicate,'arm64',native['runtime']['sqlite']['global'])

    def test_actual_two_arch_records_keep_unknown_until_missing_root_directory_receipt_arrives(self):
        data=json.loads(Path(__file__).with_name('fixtures').joinpath('sqlite-actual-runpath.json').read_text())
        for arch,value in data['architectures'].items():
            installed=value['installed'];record=installed
            with self.subTest(arch=arch),self.assertRaisesRegex(ValueError,'directory-chain receipt missing'):
                console.source_inputs('sqlite',record,installed,value['scope'],arch,value['observed_loader'])
            self.assertTrue(value['missing_fields'])


if __name__=='__main__':unittest.main()
