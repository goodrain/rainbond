#!/usr/bin/env python3
"""Resolve a real fixture dependency from an internal source with new caches.

Egress isolation is enforced by the acceptance runner/network, not this helper.
A successful local receipt is auxiliary evidence and never asserts isolation.
"""
import argparse
import ipaddress
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import fixture_server


def internal_origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != 'http' or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in ('', '/') or any(ord(c) < 33 for c in value)):
        raise ValueError('a credential-free internal HTTP origin is required')
    host = parsed.hostname
    try:
        address = ipaddress.ip_address(host)
        internal = address.is_loopback or address.is_private
    except ValueError:
        internal = host == 'localhost' or host.endswith(('.svc.cluster.local', '.internal', '.test'))
    if not internal:
        raise ValueError('public dependency origins forbidden')
    return value.rstrip('/')


def run(command, cwd, environment):
    # Upstream build output is not a metadata channel and can contain user data.
    completed = subprocess.run(command, cwd=cwd, env=environment, capture_output=True,
                               text=True, timeout=600)
    if completed.returncode:
        raise ValueError(Path(command[0]).name + ' fixture command failed; no build receipt emitted')
    return completed.stdout.strip()


def build(root, language, mirror_url, output, *, dotnet_framework="net8.0"):
    root, output = Path(root).absolute(), Path(output).absolute()
    mirror = internal_origin(mirror_url)
    if not re.fullmatch(r'net(?:8|9|10)\.0', dotnet_framework):
        raise ValueError('reviewed .NET target framework required')
    lock = fixture_server.verify(root)
    if language not in fixture_server.LANGUAGES:
        raise ValueError('unsupported fixture language')
    if language == 'maven' and lock.get('maven_plugins_ready') is not True:
        raise ValueError('Maven plugin closure missing; run connected producer hydrate-maven first')
    if output.exists() or output.is_symlink():
        raise ValueError('cold build output must be new; existing caches are never reused')
    output.mkdir(parents=True)
    app, home, cache = output / 'app', output / 'home', output / 'cache'
    shutil.copytree(root / 'samples' / language, app)
    home.mkdir()
    cache.mkdir()
    environment = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(home),
        'TMPDIR': str(output / 'tmp'), 'XDG_CACHE_HOME': str(cache / 'xdg'),
        'LANG': 'C.UTF-8', 'PYTHONNOUSERSITE': '1',
        'HTTP_PROXY': '', 'HTTPS_PROXY': '', 'ALL_PROXY': '',
        'http_proxy': '', 'https_proxy': '', 'all_proxy': '',
        'NO_PROXY': '*', 'no_proxy': '*',
    }
    (output / 'tmp').mkdir()
    for path in app.rglob('*'):
        if path.is_file() and path.suffix in ('.json', '.txt'):
            path.write_text(path.read_text().replace('@MIRROR@', mirror))
    commands = []
    if language == 'npm':
        for name in ('npm-user.conf', 'npm-global.conf'):
            (home / name).write_text('')
        environment.update({'NPM_CONFIG_CACHE': str(cache / 'npm'),
                            'NPM_CONFIG_USERCONFIG': str(home / 'npm-user.conf'),
                            'NPM_CONFIG_GLOBALCONFIG': str(home / 'npm-global.conf')})
        commands = [
            ['npm', 'install', '--ignore-scripts', '--no-audit', '--no-fund', '--registry', mirror + '/npm/'],
            ['node', 'index.js']]
    elif language == 'pip':
        checksum = lock['files']['pip/packages/offline_fixture-1.0.0-py3-none-any.whl']['sha256']
        (app / 'requirements.txt').write_text('offline-fixture==1.0.0 --hash=sha256:' + checksum + '\n')
        dependencies = app / 'dependencies'
        environment['PYTHONPATH'] = str(dependencies)
        # --isolated still reads system/site config; os.devnull disables all pip config.
        environment['PIP_CONFIG_FILE'] = os.devnull
        commands = [
            [sys.executable, '-I', '-m', 'pip', '--isolated', 'install', '--disable-pip-version-check',
             '--no-cache-dir', '--no-deps', '--require-hashes', '--index-url', mirror + '/pip/simple/',
             '--trusted-host', urlsplit(mirror).hostname, '--target', str(dependencies), '-r', 'requirements.txt'],
            [sys.executable, '-s', 'main.py']]
    elif language == 'go':
        environment.update({'GOPROXY': mirror + '/go', 'GOSUMDB': 'off', 'GOPRIVATE': '',
                            'GONOPROXY': '', 'GONOSUMDB': '', 'GOTOOLCHAIN': 'local',
                            'GOENV': 'off', 'GOFLAGS': '-mod=mod', 'GOCACHE': str(cache / 'go-build'),
                            'GOMODCACHE': str(cache / 'go-mod'), 'GOPATH': str(cache / 'gopath')})
        commands = [['go', 'build', '-o', 'probe', '.'], [str(app / 'probe')]]
    elif language == 'maven':
        repository = cache / 'maven'
        (app / 'settings.xml').write_text(
            '<settings><mirrors><mirror><id>internal</id><mirrorOf>*</mirrorOf><url>'
            + escape(mirror + '/maven/') + '</url></mirror></mirrors></settings>')
        jar = repository / 'offline/fixture/marker/1.0.0/marker-1.0.0.jar'
        commands = [
            ['mvn', '-B', '-ntp', '--settings', str(app / 'settings.xml'),
             '-Dmaven.repo.local=' + str(repository), '-DskipTests', 'package'],
            ['java', '-cp', str(app / 'target/classes') + os.pathsep + str(jar), 'Main']]
    elif language == 'nuget':
        project = app / 'probe.csproj'
        project.write_text(project.read_text().replace('net8.0', dotnet_framework))
        environment.update({'DOTNET_CLI_HOME': str(home), 'DOTNET_SKIP_FIRST_TIME_EXPERIENCE': '1',
                            'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'NUGET_PACKAGES': str(cache / 'nuget'),
                            'NUGET_HTTP_CACHE_PATH': str(cache / 'nuget-http'),
                            'NUGET_PLUGINS_CACHE_PATH': str(cache / 'nuget-plugins'), 'MSBUILDDISABLENODEREUSE': '1'})
        (app / 'NuGet.Config').write_text(
            '<configuration><packageSources><clear/><add key="internal" value="'
            + escape(mirror + '/nuget/index.json')
            + '" allowInsecureConnections="true"/></packageSources></configuration>')
        commands = [
            ['dotnet', 'restore', '--configfile', str(app / 'NuGet.Config'), '--no-cache',
             '--packages', str(cache / 'nuget'), '-p:NuGetAudit=false'],
            ['dotnet', 'build', '--no-restore', '--configuration', 'Release', '--nologo', '-p:UseSharedCompilation=false', '-nodeReuse:false'],
            ['dotnet', str(app / ('bin/Release/' + dotnet_framework + '/probe.dll'))]]
    elif language == 'composer':
        environment.update({'COMPOSER_HOME': str(home / 'composer'), 'COMPOSER_CACHE_DIR': str(cache / 'composer'),
                            'COMPOSER_NO_INTERACTION': '1', 'COMPOSER_DISABLE_NETWORK': ''})
        commands = [['composer', 'install', '--no-plugins', '--no-scripts', '--no-progress', '--no-interaction'],
                    ['php', 'main.php']]
    result = ''
    for command in commands:
        result = run(command, app, environment)
    if result != fixture_server.MARKER:
        raise ValueError('actual application output does not prove dependency consumption')
    receipt = {'schema_version': 1, 'kind': 'rainbond-fixture-cold-build', 'language': language,
               'fixture_lock_sha256': fixture_server.file_sha(root / 'fixture-lock.json'),
               'fresh_caches': True, 'egress_isolation_verified': False, 'platform_deployed': False,
               'output': result}
    (output / 'build-receipt.json').write_bytes(fixture_server.canonical(receipt) + b'\n')
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--language', required=True, choices=fixture_server.LANGUAGES)
    parser.add_argument('--mirror-url', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--dotnet-framework', default='net8.0', choices=['net8.0', 'net9.0', 'net10.0'])
    args = parser.parse_args()
    build(args.root, args.language, args.mirror_url, args.output, dotnet_framework=args.dotnet_framework)


if __name__ == '__main__':
    main()
