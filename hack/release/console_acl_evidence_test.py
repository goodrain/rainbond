"""Receipt/consumer boundaries only; fixture success is never native authority."""
import copy
import gzip
import io
from pathlib import Path
import struct
import tarfile
import tempfile
import unittest

import console_acl_evidence as acl


class ACLReceiptTests(unittest.TestCase):
    def normal(self):
        return {'schema':1,'installation_receipt_sha256':'a'*64,
                'loaded_library_path':'/usr/lib/x86_64-linux-gnu/libacl.so.1.1.2302','loaded_library_sha256':'b'*64,
                'checks':[{'command':name,'arguments_are_fixed_scratch_fixtures':True}for name in ['tar','tar','cp','cp','cp','sed','install','mv','mv']],
                'cp_existing_directory_owner_update_fixture_checked':True,'shadow_normal_file_directory_and_FIFO_FD_interfaces':True,
                'ordinary_native_functionality_checked':True,'kernel':'test-fixture-only','old_target_profile_acceptance_is_separate':True,
                'whole_image_CVE_or_absence_disposition':False}

    def test_normal_receipt_requires_all_original_scratch_cases_and_actual_provider(self):
        receipt=self.normal();acl.normal_receipt(receipt,'a'*64,receipt['loaded_library_path'],'b'*64)
        for change in ['missing','reordered','provider','installation','scratch','shadow','cp-owner','whole-image']:
            bad=copy.deepcopy(receipt)
            if change=='missing':bad['checks'].pop()
            elif change=='reordered':bad['checks'].reverse()
            elif change=='provider':bad['loaded_library_sha256']='c'*64
            elif change=='installation':bad['installation_receipt_sha256']='c'*64
            elif change=='scratch':bad['checks'][0]['arguments_are_fixed_scratch_fixtures']=False
            elif change=='shadow':bad['shadow_normal_file_directory_and_FIFO_FD_interfaces']=False
            elif change=='cp-owner':bad['cp_existing_directory_owner_update_fixture_checked']=False
            else:bad['whole_image_CVE_or_absence_disposition']=True
            with self.subTest(change=change),self.assertRaises(ValueError):acl.normal_receipt(bad,'a'*64,receipt['loaded_library_path'],'b'*64)

    def test_closed_provider_and_consumer_graph_rejects_unknown_routes(self):
        provider='/usr/lib/x86_64-linux-gnu/libacl.so.1.1.2302';consumers=['/usr/bin/cp','/usr/bin/tar']
        rows=[{'resolved_path':provider[1:],'path':provider[1:],'soname':['libacl.so.1'],'needed':['libc.so.6'],'defined_symbols':['acl_get_fd@@ACL_1.0'],'ACL_interface_symbols':[]}]
        rows += [{'path':name[1:],'resolved_path':name[1:],'soname':[],'needed':['libacl.so.1'],'defined_symbols':[],'ACL_interface_symbols':['acl_get_fd@ACL_1.0']}for name in consumers]
        aliases=[{'alias':'usr/lib/x86_64-linux-gnu/libacl.so.1','canonical':provider[1:]}]
        acl.closed_graph(rows,aliases,provider,consumers)
        for change in ['unknown-consumer','extra-provider','absolute-alias','relative-path','renamed-provider']:
            bad=copy.deepcopy(rows);links=copy.deepcopy(aliases)
            if change=='unknown-consumer':bad.append({**bad[-1],'path':'opt/unknown','resolved_path':'opt/unknown'})
            elif change=='extra-provider':bad.append({**bad[0],'path':'opt/libacl.so.1','resolved_path':'opt/libacl.so.1'})
            elif change=='absolute-alias':
                links.append({'alias':'opt/acl-provider','canonical':provider[1:]});bad.append({**bad[-1],'path':'opt/unknown','resolved_path':'opt/unknown','needed':['/opt/acl-provider']})
            elif change=='relative-path':bad[1]['needed']=['relative/libacl.so.1']
            else:bad.append({**bad[0],'path':'opt/renamed.so','resolved_path':'opt/renamed.so','soname':[]})
            with self.subTest(change=change),self.assertRaises(ValueError):acl.closed_graph(bad,links,provider,consumers)

    def test_unlinked_dlopen_ELF_literal_is_an_unknown_caller(self):
        scope={'subject':{'architecture':'amd64'},'complete_rootfs_inventory':[
            {'path':'opt/unlinked','resolved_path':'opt/unlinked','sha256':'a'*64,'elf_magic':True},
            {'path':'usr/bin/cp','resolved_path':'usr/bin/cp','sha256':'b'*64,'elf_magic':True}],
            'all_dpkg_file_lists_and_md5sums':[],
            'libacl_consumer_scope':{'literal_or_dlopen_leads':[{'path':'opt/unlinked'},{'path':'usr/bin/cp'}]}}
        result=acl.classify_leads('/no-files-are-read-for-ELF-fixtures',scope)
        self.assertEqual([r['classification']for r in result],['unknown','ELF_checked_by_closed_graph'])

    def test_gzip_plain_and_nested_tar_bodies_are_completely_inspected(self):
        import platform_console_scope as scope
        body=b'ordinary libacl.so.1 metadata'
        nested=io.BytesIO()
        with tarfile.open(fileobj=nested,mode='w')as tf:
            entry=tarfile.TarInfo('ordinary.txt');entry.size=len(body);tf.addfile(entry,io.BytesIO(body))
        with tempfile.TemporaryDirectory()as directory:
            for name,raw in [('ordinary.txt.gz',body),('ordinary.tar.gz',nested.getvalue())]:
                path=Path(directory)/name;path.write_bytes(gzip.compress(raw,mtime=0));result=scope.payload_members(path)
                self.assertEqual(result['errors_or_unexamined'],[])
                self.assertTrue(any('libacl_literal'in row.get('feature_ids',[])for row in result['members']))

    def test_auxiliary_cache_is_structured_data_and_rejects_malformed_entries(self):
        table=b'\0libacl.so.1\0'
        body=b'glibc-ld.so.auxcache-2.0'+struct.pack('<II',1,len(table))+b'\0'*32+struct.pack('<iII',1,1,0)+b'\0'*4+table
        self.assertTrue(acl.aux_cache_data(body))
        for bad in [body[:-1],body+b'\0',body.replace(b'libacl.so.1',b'/tmp/evil.x'),b'\x7fELF'+body]:
            with self.subTest(bad_size=len(bad)):self.assertFalse(acl.aux_cache_data(bad))


if __name__=='__main__':unittest.main()
