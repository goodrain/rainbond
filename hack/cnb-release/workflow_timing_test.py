import unittest
import workflow_timing as timing


class WorkflowTimingTests(unittest.TestCase):
    def test_numbered_parallel_steps_report_wall_time_not_sum_and_utc_start_end(self):
        run={'id':123,'run_attempt':1,'head_sha':'a'*40,'repository':{'full_name':'goodrain/rainbond'},'created_at':'2026-12-05T00:00:00Z','run_started_at':'2026-12-05T00:00:00Z','conclusion':'success'}
        jobs=[{'id':n,'run_id':123,'run_attempt':1,'head_sha':'a'*40,'name':'native-'+str(n),'started_at':'2026-12-05T00:00:00Z','steps':[{'number':1,'name':'Build fixture','started_at':'2026-12-05T00:00:00Z','completed_at':'2026-12-05T00:00:10Z','conclusion':'success'}]}for n in(1,2)]
        result=timing.collect(123,1,lambda path:run if'jobs?'not in path else{'jobs':jobs})
        self.assertEqual(result['elapsed_wall_ms'],10000);self.assertEqual(sum(row['duration_ms']for row in result['steps']),20000)
        self.assertEqual(len(result['steps']),2);self.assertIsInstance(result['steps'][0]['started_at_epoch_ms'],int)
    def test_wrong_source_rejected_and_sensitive_looking_labels_not_echoed(self):
        with self.assertRaises(ValueError):timing.collect(123,1,lambda path:{})
        self.assertEqual(timing.label('https://private.example/credential'),'workflow step')
