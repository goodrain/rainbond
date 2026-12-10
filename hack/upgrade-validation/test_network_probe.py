import copy
import unittest
import network_probe


# capability_id: rainbond.upgrade-validation.actual-pod-network-isolation
class ActualPodNetworkTests(unittest.TestCase):
    def valid(self):
        return {'internal_dns_resolved': True, 'internal_http_status': 200,
                'external_ipv4': {'connected': False}, 'external_ipv6': {'connected': False},
                'external_dns_v4': {'received': False}, 'external_dns_v6': {'received': False},
                'embedded_docker_dns': {'received': False}, 'configured_dns_external': [{'received': True, 'rcode': 2}]}

    def test_host_failure_without_real_internal_pod_route_cannot_pass(self):
        self.assertTrue(network_probe.validate_result(self.valid()))
        for key, value in [('internal_dns_resolved', False), ('internal_http_status', 503)]:
            observed = self.valid(); observed[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                network_probe.validate_result(observed)
        with self.assertRaises(ValueError): network_probe.validate_result({})

    def test_any_real_public_or_dns_response_disqualifies_isolation(self):
        for key in ('external_ipv4', 'external_ipv6', 'external_dns_v4', 'external_dns_v6', 'embedded_docker_dns'):
            value = self.valid(); value[key] = {'connected': True, 'received': True}
            with self.subTest(key=key), self.assertRaises(ValueError): network_probe.validate_result(value)
        for rcode in (0, 3):
            value = self.valid(); value['configured_dns_external'] = [{'received': True, 'rcode': rcode}]
            with self.subTest(rcode=rcode), self.assertRaises(ValueError): network_probe.validate_result(value)
