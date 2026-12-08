"""Exact reviewed source branch; diagnostic image IDs confer no future authority."""
import copy
import json
from pathlib import Path
import unittest

import platform_console_security as console


class Util78409Tests(unittest.TestCase):
    def fixture(self):
        policy=json.loads(Path(console.__file__).with_name('console-util-78409-source-condition.json').read_text())
        source={'version':policy['version'],'archive_sha256':policy['archive_sha256'],
                'authenticated_signing_fingerprint':policy['signer'],'source_was_patched':True,
                'reviewed_source_patches':copy.deepcopy(policy['approved_maintenance_patches'])}
        files=dict(policy['branch_source_hashes'])
        for patch in policy['approved_maintenance_patches']:files.update({p:r['after_sha256']for p,r in patch['files'].items()})
        return policy,source,files

    # capability_id: rainbond.release.console-util78409-exact-source-branch
    def test_reviewed_signed_tuple_and_exact_maintenance_source_bytes_match(self):
        policy,source,files=self.fixture()
        self.assertTrue(console.util_source_condition(source,files,require_branch=True))
        self.assertEqual(len(policy['branch_source_hashes']),6)
        self.assertEqual(set(policy['approved_maintenance_patches'][0]['files']),
                         {'include/fileutils.h','lib/fileutils.c','libmount/src/hook_idmap.c'})
        self.assertFalse(policy['diagnostic_subject_digest_allowlist'])
        self.assertNotIn('subjects',policy);self.assertNotIn('image',policy);self.assertNotIn('config',policy)

    def test_missing_changed_or_additional_patch_and_control_path_never_match(self):
        for change in ('archive','version','missing-patch','extra-patch','patch-sha','file-set','before','after','branch','missing-source','extra-source'):
            _,source,files=self.fixture()
            if change=='archive':source['archive_sha256']='0'*64
            elif change=='version':source['version']='2.42.2'
            elif change=='missing-patch':source['reviewed_source_patches']=[]
            elif change=='extra-patch':source['reviewed_source_patches'].append(copy.deepcopy(source['reviewed_source_patches'][0]))
            elif change=='patch-sha':source['reviewed_source_patches'][0]['sha256']='0'*64
            elif change=='file-set':source['reviewed_source_patches'][0]['files']['libmount/src/hook_mount.c']={'before_sha256':'0'*64,'after_sha256':'1'*64}
            elif change in('before','after'):source['reviewed_source_patches'][0]['files']['include/fileutils.h'][change+'_sha256']='0'*64
            elif change=='branch':files['libmount/src/hook_subdir.c']='0'*64
            elif change=='missing-source':files.pop('libmount/src/context.c')
            else:files['unreviewed.c']='0'*64
            with self.subTest(change=change),self.assertRaises(ValueError):console.util_source_condition(source,files,require_branch=True)

    def test_source_condition_alone_does_not_clear_a_row_without_normal_native_receipts(self):
        from platform_console_security_test import ConsoleEvidenceTests,SUBJECT
        helper=ConsoleEvidenceTests();helper.setUp()
        try:
            _,metadata,scope=helper.fixture();raw=helper.raw('CVE-2026-78409')
            result=console.inspect_candidate(SUBJECT,scope,metadata,[(raw,'f'*64)])
            self.assertEqual(result['decisions'][0]['decision'],'unknown')
            self.assertTrue(console.remaining_problems(raw,'f'*64,console.e.problems(raw),result))
        finally:helper.doCleanups()


if __name__=='__main__':unittest.main()
