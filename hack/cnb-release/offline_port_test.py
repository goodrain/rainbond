import unittest
import offline_port
import offline_pipeline


class PortCompatibilityTests(unittest.TestCase):
    def test_only_effective_port_changes_in_the_copy_and_both_formats_match(self):
        sentinel=object();tools={'server':{'host':'fixture.invalid','port':2200}}
        for value in('2200','ssh-port-v1:2200'):
            original={'CNB_TRANSFER_SSH_HOST':'fixture.invalid','CNB_TRANSFER_SSH_PORT':value,'OPAQUE_UNCHANGED':sentinel}
            effective=offline_pipeline.require_server(tools,original)
            self.assertEqual(effective['CNB_TRANSFER_SSH_PORT'],'2200');self.assertEqual(original['CNB_TRANSFER_SSH_PORT'],value)
            self.assertIs(effective['OPAQUE_UNCHANGED'],sentinel);self.assertEqual(set(original),set(effective))
    def test_unknown_tags_invalid_ranges_and_whitespace_fail_without_echoing_value(self):
        for value in(None,True,'','0','65536','02200','+2200','ssh-port-v1:','ssh-port-v2:2200','ssh-port-v1:2200\n'):
            with self.subTest(value_type=type(value).__name__),self.assertRaises(ValueError):offline_port.normalize(value)


if __name__=='__main__':unittest.main()
