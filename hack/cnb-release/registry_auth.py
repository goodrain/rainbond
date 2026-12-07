#!/usr/bin/env python3
"""Route a complete credential pair only to its configured registry host."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess

DOCKER_HUB_HOSTS = {'docker.io', 'index.docker.io', 'registry-1.docker.io'}


def credentials(registry, environment, optional=False):
    if (not isinstance(registry, str) or not re.fullmatch(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+', registry)
            or '..' in registry):
        raise ValueError('registry authentication requires a valid registry namespace')
    host = registry.split('/', 1)[0]
    dedicated = tuple(environment.get(name, '') for name in ('CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD'))
    if any(dedicated):
        if not all(dedicated):
            raise ValueError('configure the dedicated CNB registry username and password as a complete pair')
        return host, *dedicated
    if host not in DOCKER_HUB_HOSTS:
        if optional:
            return None
        raise ValueError('this registry requires its dedicated CNB credential pair; Docker Hub credentials cannot be used')
    fallback = tuple(environment.get(name, '') for name in ('DOCKER_USERNAME', 'DOCKER_PASSWORD'))
    if all(fallback):
        return host, *fallback
    if any(fallback):
        raise ValueError('configure the Docker Hub username and password as a complete pair')
    if optional:
        return None
    raise ValueError('configure a complete candidate registry credential pair')


def login(registry, environment, clients=('docker',), optional=False, authfile=None):
    selected = credentials(registry, environment, optional)
    if selected is None:
        return False
    host, username, password = selected
    if any(client not in ('docker', 'skopeo') for client in clients) or ('skopeo' in clients and not authfile):
        raise ValueError('registry login needs supported clients and an explicit Skopeo auth file')
    credential_keys = {'CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD', 'DOCKER_USERNAME', 'DOCKER_PASSWORD'}
    child_environment = {key: value for key, value in environment.items() if key not in credential_keys}
    for client in clients:
        command = [client, 'login']
        if client == 'skopeo':
            command += ['--authfile', str(authfile)]
        command += [host, '--username', username, '--password-stdin']
        result = subprocess.run(command, env=child_environment, input=password + '\n', text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        if result.returncode:
            # Child output and command exceptions may expose authentication data.
            raise ValueError(client + ' registry login failed; check its configured credential pair')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lock', required=True)
    parser.add_argument('--clients', nargs='+', choices=('docker', 'skopeo'), default=['docker'])
    parser.add_argument('--authfile')
    parser.add_argument('--optional', action='store_true')
    args = parser.parse_args()
    try:
        lock = json.loads(Path(args.lock).read_text())
        login(lock['registry'], dict(os.environ), args.clients, args.optional, args.authfile)
    except (ValueError, KeyError, OSError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()
