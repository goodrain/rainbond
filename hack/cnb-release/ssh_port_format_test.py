"""The public endpoint stays identical; malformed settings reveal no value."""
import unittest
import ssh_auth


class PortSettingTests(unittest.TestCase):
    def test_tagged_and_legacy_values_select_the_same_endpoint(self):
        for port in ('1','2200','65535'):
            with self.subTest(port=port):
                self.assertEqual(ssh_auth.normalize_port(port),port)
                self.assertEqual(ssh_auth.normalize_port('ssh-port-v1:'+port),port)

    def test_invalid_values_preserve_safe_existing_diagnostic(self):
        for value in (None,True,2200,'','0','65536','02200','+2200','2.2e3','2200\n',
                      'ssh-port-v1:','ssh-port-v1:0','ssh-port-v1:65536',
                      'ssh-port-v2:2200','ssh-port-v1:2200\n','ssh-port-v1:'+'x'*64):
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaises(ssh_auth.ProbeDiagnostic)as raised:
                    ssh_auth.normalize_port(value)
                self.assertEqual(raised.exception.record(),{'stage':'credential_field','exit_code':2,'field':'PORT'})
                self.assertEqual(str(raised.exception),'credential_field')


if __name__=='__main__':
    unittest.main()
