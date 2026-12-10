#!/usr/bin/env python3
"""Tool-only namespace smoke; never an installation acceptance receipt."""
import json
from pathlib import Path
import socket
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from disconnected_runtime import NetworkFence


def public_probe():
    return subprocess.run(['curl', '--noproxy', '*', '--silent', '--fail', '--connect-timeout', '5', '--max-time', '10',
                           'https://1.1.1.1'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode == 0


def main():
    # This helper is invoked only inside a newly created NET_ADMIN container.
    # It does not set RUNNER_ENVIRONMENT or pretend to be a hosted installation.
    if not Path('/.dockerenv').exists():
        raise SystemExit('dedicated container network namespace required')
    result = {'kind': 'rainbond-network-fence-tool-smoke', 'test_only': True,
              'platform_deployed': False, 'before_public_connection': public_probe()}
    if not result['before_public_connection']:
        result['blocked_reason'] = 'public_baseline_connection_unavailable'
        print(json.dumps(result))
        return 1
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as source:
        source.connect(('1.1.1.1', 443))
        node_ip = source.getsockname()[0]
    with NetworkFence('rbacc123a1', node_ip) as fence:
        result['isolated_checks'] = fence.verify()
    result['after_public_connection'] = public_probe()
    print(json.dumps(result, sort_keys=True))
    return 0 if result['after_public_connection'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
