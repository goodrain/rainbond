import io
from pathlib import Path
import tempfile
import unittest
import zipfile

import platform_console_scope as scope


def zipped(name,body):
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w')as archive:archive.writestr(name,body)
    return out.getvalue()


class CarrierInspectionTests(unittest.TestCase):
    # capability_id: rainbond.release.console-native-bounded-carrier-inspection
    def test_nested_wheel_zip_egg_members_are_inspected_by_magic_without_execution(self):
        with tempfile.TemporaryDirectory()as directory:
            path=Path(directory)/'setuptools-fixture.whl'
            path.write_bytes(zipped('tests/example.egg',zipped('example.py',b'print("fixture only; never execute")')))
            result=scope.payload_members(path)
            self.assertEqual(result['errors_or_unexamined'],[])
            self.assertTrue(any(row['path'].endswith('example.egg!example.py')and row.get('sha256')for row in result['members']))
            self.assertFalse(result['candidate_code_executed'])

    def test_plain_alternatives_state_is_parsed_instead_of_assumed_to_be_gzip(self):
        with tempfile.TemporaryDirectory()as directory:
            path=Path(directory)/'var/lib/dpkg/alternatives/builtins.7.gz';path.parent.mkdir(parents=True)
            body=b'auto\n/usr/share/man/man7/builtins.7.gz\n\n/usr/share/man/man7/bash-builtins.7.gz\n10\n\n'
            path.write_bytes(body);result=scope.payload_members(path)
            self.assertEqual(result['errors_or_unexamined'],[])
            self.assertEqual(result['members'][0]['kind'],'plain-dpkg-alternatives')
            path.write_bytes(b'unrecognized state with a misleading gzip suffix')
            self.assertTrue(scope.payload_members(path)['errors_or_unexamined'])

    def test_suffix_and_depth_cannot_be_used_to_skip_unknown_payload(self):
        with tempfile.TemporaryDirectory()as directory:
            path=Path(directory)/'unknown.gz';path.write_bytes(b'not gzip and not alternatives')
            self.assertTrue(scope.payload_members(path)['errors_or_unexamined'])
            data=b'fixture'
            for _ in range(7):data=zipped('nested.zip',data)
            path.write_bytes(data)
            self.assertTrue(scope.payload_members(path)['errors_or_unexamined'])


if __name__=='__main__':unittest.main()
