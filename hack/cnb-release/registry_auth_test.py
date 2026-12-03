"""Keep fallback credentials on Docker Hub and reject mixed credential pairs."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import registry_auth


class RegistryAuthTests(unittest.TestCase):
    def test_partial_dedicated_pair_never_mixes_with_fallback(self):
        for field in ('CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD'):
            for optional in (False, True):
                environment = {'DOCKER_USERNAME': 'hub-user', 'DOCKER_PASSWORD': 'hub-fixture', field: 'dedicated-fixture'}
                with self.subTest(field=field, optional=optional), patch('registry_auth.subprocess.run') as run:
                    with self.assertRaises(ValueError):
                        registry_auth.login('docker.io/rainbond', environment, optional=optional)
                    run.assert_not_called()

    def test_hub_fallback_is_never_sent_to_another_host(self):
        environment = {'DOCKER_USERNAME': 'hub-user', 'DOCKER_PASSWORD': 'hub-fixture'}
        with patch('registry_auth.subprocess.run') as run:
            with self.assertRaises(ValueError):
                registry_auth.login('registry.example.invalid/rainbond', environment)
            self.assertFalse(registry_auth.login('registry.example.invalid/rainbond', environment, optional=True))
            run.assert_not_called()
        for host in registry_auth.DOCKER_HUB_HOSTS:
            self.assertEqual(registry_auth.credentials(host + '/rainbond', environment), (host, 'hub-user', 'hub-fixture'))

    def test_dedicated_pair_and_password_stdin_are_used_for_both_clients(self):
        environment = {'CNB_REGISTRY_USERNAME': 'dedicated-user', 'CNB_REGISTRY_PASSWORD': 'dedicated-fixture',
                       'DOCKER_USERNAME': 'hub-user', 'DOCKER_PASSWORD': 'hub-fixture'}
        with patch('registry_auth.subprocess.run', return_value=SimpleNamespace(returncode=0)) as run:
            self.assertTrue(registry_auth.login('registry.example.invalid/rainbond', environment,
                                               clients=('docker', 'skopeo'), authfile='/private/auth.json'))
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertIn('registry.example.invalid', call.args[0])
            self.assertIn('dedicated-user', call.args[0])
            self.assertNotIn('dedicated-fixture', call.args[0])
            self.assertEqual(call.kwargs['input'], 'dedicated-fixture\n')
            self.assertTrue({'CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD', 'DOCKER_USERNAME', 'DOCKER_PASSWORD'}.isdisjoint(call.kwargs['env']))

    def test_anonymous_public_reads_need_no_password_and_login_errors_hide_child_output(self):
        self.assertIsNone(registry_auth.credentials('docker.io/rainbond', {}, optional=True))
        with patch('registry_auth.subprocess.run', return_value=SimpleNamespace(returncode=1, stderr='unrelated-data')):
            with self.assertRaises(ValueError) as error:
                registry_auth.login('docker.io/rainbond', {'DOCKER_USERNAME': 'fixture', 'DOCKER_PASSWORD': 'fixture-value'})
        self.assertNotIn('unrelated-data', str(error.exception))


if __name__ == '__main__':
    unittest.main()
