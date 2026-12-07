"""Server targets originate only in trusted settings, never plan-selected endpoints."""
import copy,unittest
import offline_pipeline,offline_port

class ServerTargetTests(unittest.TestCase):
 def fixture(self):
  env={'CNB_TRANSFER_SSH_HOST':'delivery.example.invalid','CNB_TRANSFER_SSH_PORT':'ssh-port-v1:2200'}
  tools={'schema_version':1,'kind':'rainbond-offline-tools','roi_repository':'example/roi','go_version':'1.25.0','compressor':{'url':'https://public.example/zstd','sha256':'a'*64,'size':100},'tosutil':{'url':'https://public.example/tos','sha256':'b'*64,'size':100},'platform_archive_limit':1024,'bootstrap_limit':1024,'server':{'host':'delivery.example.invalid','port':2200}}
  return env,tools
 def test_trusted_secret_endpoint_and_tagged_port_authorize_exact_plan(self):
  env,tools=self.fixture();self.assertEqual(offline_port.trusted_server(env),tools['server']);offline_pipeline.check_tools(tools,env)
  actual=offline_pipeline.require_server(tools,env);self.assertEqual(actual['CNB_TRANSFER_SSH_PORT'],'2200');self.assertEqual(env['CNB_TRANSFER_SSH_PORT'],'ssh-port-v1:2200')
 def test_missing_config_and_untrusted_plan_selected_destination_fail_closed(self):
  env,tools=self.fixture()
  for field in env:
   missing=dict(env);missing.pop(field)
   with self.subTest(field=field),self.assertRaises(ValueError):offline_pipeline.check_tools(tools,missing)
  for field,value in [('host','other.example.invalid'),('port',2201)]:
   changed=copy.deepcopy(tools);changed['server'][field]=value
   with self.subTest(field=field),self.assertRaises(ValueError):offline_pipeline.check_tools(changed,env)
  with self.assertRaises(ValueError):offline_pipeline.check_tools(tools,{})
 def test_invalid_host_or_port_is_never_echoed_or_defaulted(self):
  env,tools=self.fixture()
  for field,value in [('CNB_TRANSFER_SSH_HOST','not/allowed-canary'),('CNB_TRANSFER_SSH_PORT','not-a-port-canary')]:
   changed=dict(env);changed[field]=value
   with self.subTest(field=field),self.assertRaises(ValueError) as caught:offline_pipeline.check_tools(tools,changed)
   self.assertNotIn(value,str(caught.exception))

if __name__=='__main__':unittest.main()
