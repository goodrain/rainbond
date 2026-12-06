import unittest
import phase_log


class PhaseLogTests(unittest.TestCase):
    def test_monotonic_duration_and_bytes_are_separate_safe_wall_time(self):
        values=iter((4.0,5.25));events=[];log=phase_log.Log('arm64',2,emit=events.append,clock=lambda:next(values),wall_clock=lambda:1700000000.0)
        with log.phase('ssh_data_transfer',bytes=100)as row:row['bytes']=80
        self.assertEqual(events[0],{'phase':'ssh_data_transfer','architecture':'arm64','attempt':2,'state':'phase_started','bytes':100,'runner':'gha','parent_phase':'root','started_at_epoch_ms':1700000000000})
        self.assertEqual(events[1]['duration_ms'],1250);self.assertEqual(events[1]['bytes'],80);self.assertTrue(events[1]['success'])
        self.assertNotIn('sum',log.summary());self.assertNotIn('url',repr(events))
        self.assertEqual(events[1]['finished_at_epoch_ms'],1700000000000)
        self.assertTrue(phase_log.valid_event(events[1],'arm64',2))
        changed=dict(events[1],hostname='CREDENTIAL_BOUNDARY_CANARY');self.assertFalse(phase_log.valid_event(changed,'arm64',2))
    def test_failure_emits_fixed_metadata_without_exception_or_argv(self):
        values=iter((1.0,1.5));log=phase_log.Log('amd64',1,clock=lambda:next(values),wall_clock=lambda:1700000000.0)
        with self.assertRaises(ValueError):
            with log.phase('tos_put'):raise ValueError('CREDENTIAL_BOUNDARY_CANARY')
        self.assertFalse(log.events[-1]['success']);self.assertNotIn('CANARY',repr(log.summary()))
        with self.assertRaises(ValueError):
            with log.phase('https://sensitive.example/'):pass
