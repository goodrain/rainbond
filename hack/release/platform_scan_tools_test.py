import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import platform_scan_tools as tools


class ToolTests(unittest.TestCase):
    def test_tool_children_get_anonymous_configuration_and_no_tokens_or_vex_environment(self):
        with tempfile.TemporaryDirectory()as folder,patch.dict(os.environ,{'GH_TOKEN':'fixture','CROSS_REPO_RELEASE_TOKEN':'fixture','TRIVY_VEX':'fixture','HTTP_PROXY':'http://127.0.0.1:3128'},clear=True):
            env=tools.environment(folder)
            self.assertFalse({'GH_TOKEN','CROSS_REPO_RELEASE_TOKEN','TRIVY_VEX'}&env.keys())
            self.assertEqual(json.loads((Path(env['DOCKER_CONFIG'])/'config.json').read_text()),{'auths':{}})

    def test_trivy_commands_are_fixed_same_cache_and_keep_unfixed_findings(self):
        calls=[]
        with patch.object(tools,'command',side_effect=lambda args,env,**kw:calls.append(args)):
            tools.trivy({'trivy':'trivy'},{},'/fixed-cache','image','image.tar','raw.json')
            tools.trivy({'trivy':'trivy'},{},'/fixed-cache','rootfs','physical','raw-rootfs.json')
        for command in calls:
            self.assertIn('--skip-db-update',command);self.assertIn('--ignore-unfixed=false',command)
            self.assertEqual(command[command.index('--ignorefile')+1],'/dev/null')
            self.assertEqual(command[command.index('--vex')+1],'')
            self.assertEqual(command[command.index('--cache-dir')+1],'/fixed-cache')

    def test_tool_failure_does_not_expose_private_stderr(self):
        with patch.object(tools.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout=b'',stderr=b'private-source-fixture')):
            with self.assertRaises(ValueError)as failure:tools.command(['scanner'],{})
            self.assertNotIn('private-source-fixture',str(failure.exception))


if __name__=='__main__':unittest.main()
