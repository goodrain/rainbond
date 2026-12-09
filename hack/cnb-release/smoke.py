#!/usr/bin/env python3
"""Build and run one small application per language with the catalog's builder.

Runs on a native runner of --architecture; languages the catalog does not
support on that architecture (PHP on arm64) are skipped and reported.
"""
import argparse
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent

PHP_COMPOSER_JSON = '{"name":"rainbond/php-security-smoke","require":{}}\n'
# Composer 2.11.3 Locker::getContentHash parses empty objects as arrays, sorts
# relevant keys and JSON-escapes slashes. Its exact fixture hash is recorded here.
PHP_COMPOSER_LOCK = json.dumps({
    'content-hash': '934bde2136ff0ae1a6a72874c13ea61c', 'packages': [], 'packages-dev': [],
    'aliases': [], 'minimum-stability': 'stable', 'stability-flags': {},
    'prefer-stable': False, 'prefer-lowest': False, 'platform': {}, 'platform-dev': {},
    'plugin-api-version': '2.11.0'}, indent=2) + '\n'


def verify_http(image, architecture, timeout=60):
    container = subprocess.run(['docker', 'run', '-d', '--rm', '--platform', 'linux/' + architecture,
        '-e', 'PORT=8080', '-p', '127.0.0.1::8080', image], text=True, capture_output=True, check=True).stdout.strip()
    try:
        address = subprocess.run(['docker', 'port', container, '8080/tcp'], text=True, capture_output=True, check=True).stdout.strip()
        if not re.fullmatch(r'127\.0\.0\.1:\d+', address):
            raise ValueError('smoke container did not expose a loopback HTTP port')
        deadline = time.monotonic() + timeout
        # This URL comes from the local Docker port binding, never a manifest.
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen('http://' + address, timeout=5) as response:
                    body = response.read(1024 * 1024)
                    if response.status == 200 and b'cnb-smoke' in body:
                        return body
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(1)
        raise ValueError('built web application did not serve the expected HTTP response')
    finally:
        subprocess.run(['docker', 'rm', '-f', container], check=True)


def fixtures(languages):
    defaults = {key: next(row['version'] for row in values if row['default']) for key, values in languages.items()}
    node = {'name': 'cnb-smoke', 'version': '1.0.0', 'scripts': {'start': 'node index.js'}}
    return {
        'java': ({'pom.xml': '''<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>
<groupId>com.rainbond</groupId><artifactId>smoke</artifactId><version>1.0</version>
<properties><maven.compiler.source>''' + defaults['java'] + '''</maven.compiler.source><maven.compiler.target>''' + defaults['java'] + '''</maven.compiler.target></properties>
<build><plugins><plugin><artifactId>maven-jar-plugin</artifactId><version>3.3.0</version><configuration><archive><manifest><mainClass>Main</mainClass></manifest></archive></configuration></plugin></plugins></build></project>''',
            'src/main/java/Main.java': 'public class Main { public static void main(String[] args) { System.out.println("cnb-smoke"); } }'}, {'BP_JVM_VERSION': defaults['java']}),
        'go': ({'go.mod': 'module rainbond.com/smoke\n\ngo ' + defaults['golang'] + '.0\n',
            'main.go': 'package main\nimport "fmt"\nfunc main(){fmt.Println("cnb-smoke")}\n'}, {'BP_GO_VERSION': defaults['golang'] + '.*'}),
        'python': ({'requirements.txt': '', 'app.py': 'print("cnb-smoke")\n', 'Procfile': 'web: python app.py\n'}, {'BP_CPYTHON_VERSION': defaults['python'] + '.*'}),
        'dotnet': ({'smoke.csproj': '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net' + defaults['dotnet'] + '</TargetFramework></PropertyGroup></Project>',
            'Program.cs': 'System.Console.WriteLine("cnb-smoke");'}, {'BP_DOTNET_FRAMEWORK_VERSION': defaults['dotnet']}),
        'php': ({'composer.json': PHP_COMPOSER_JSON, 'composer.lock': PHP_COMPOSER_LOCK,
                 'index.php': '<?php echo "cnb-smoke";'}, {'BP_PHP_VERSION': defaults['php'] + '.*'}),
        'npm': ({'package.json': json.dumps(node), 'index.js': 'console.log("cnb-smoke");'}, {'BP_NODE_VERSION': defaults['nodejs']}),
        'pnpm': ({'package.json': json.dumps({**node, 'scripts': {'start': 'pnpm exec node index.js'}}), 'pnpm-lock.yaml': "lockfileVersion: '9.0'\nsettings:\n  autoInstallPeers: true\n  excludeLinksFromLockfile: false\nimporters:\n  .: {}\n", 'index.js': 'console.log("cnb-smoke");'}, {'BP_NODE_VERSION': defaults['nodejs']}),
        'yarn': ({'package.json': json.dumps({**node, 'packageManager': 'yarn@1.22.22'}), 'yarn.lock': '# yarn lockfile v1\n', 'index.js': 'console.log("cnb-smoke");'}, {'BP_NODE_VERSION': defaults['nodejs']}),
        'nginx': ({'package.json': json.dumps({**node, 'scripts': {'build': 'node build.js'}}),
            'build.js': 'const fs=require("fs");fs.mkdirSync("dist",{recursive:true});fs.writeFileSync("dist/index.html","cnb-smoke");'},
            {'BP_NODE_VERSION': defaults['nodejs'], 'BP_NODE_RUN_SCRIPTS': 'build', 'BP_WEB_SERVER': 'nginx', 'BP_WEB_SERVER_ROOT': 'dist'}),
    }

FIXTURE_LANGUAGES = {"go": "golang", "npm": "nodejs", "pnpm": "nodejs", "yarn": "nodejs", "nginx": "nodejs"}


def select_fixtures(catalog, architecture):
    if architecture not in ("amd64", "arm64"):
        raise ValueError('unknown smoke target architecture')
    scope = catalog.get('language_architectures')
    if not isinstance(scope, dict) or set(scope) != set(catalog['languages']):
        raise ValueError('smoke requires actual language architecture inventory')
    selected = {}
    for name, fixture in fixtures(catalog['languages']).items():
        language = FIXTURE_LANGUAGES.get(name, name)
        supported = scope.get(language)
        if (not isinstance(supported, list) or not supported
                or any(arch not in ('amd64', 'arm64') for arch in supported)
                or len(set(supported)) != len(supported)):
            raise ValueError('invalid language architecture support')
        if architecture in supported:
            selected[name] = fixture
        else:
            message = f"Skipped {language.upper()} smoke on {architecture}: not supported by this release's actual builder inventory; supported: {', '.join(supported)}."
            print(message)
            if os.environ.get('GITHUB_STEP_SUMMARY'):
                with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
                    summary.write(message + '\n')
    if not selected:
        raise ValueError('no verified language fixtures support this architecture')
    return selected


def smoke(catalog, architecture, name, files, env):
    php = name == 'php'
    image = 'cnb-smoke-' + name + ':' + architecture
    with tempfile.TemporaryDirectory() as directory:
        for relative, contents in files.items():
            path = Path(directory) / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
        command = ['pack', 'build', image, '--path', directory, '--pull-policy', 'if-not-present',
                   '--builder', catalog['images']['php_builder' if php else 'builder'],
                   '--run-image', catalog['images']['php_run' if php else 'run'],
                   '--platform', 'linux/' + architecture,
                   '--env', 'BP_DEPENDENCY_MIRROR=' + catalog['dependency_mirror']]
        for key, value in env.items():
            command += ['--env', key + '=' + value]
        subprocess.run(command, check=True)
    try:
        if name in ('nginx', 'php'):
            verify_http(image, architecture)
        else:
            result = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/' + architecture, image],
                                    text=True, capture_output=True, check=True)
            if 'cnb-smoke' not in result.stdout:
                raise ValueError(name + ': built image did not print cnb-smoke')
    finally:
        subprocess.run(['docker', 'image', 'rm', '-f', image], check=False, capture_output=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, default=HERE / 'cnb-catalog.json')
    parser.add_argument('--architecture', choices=['amd64', 'arm64'], required=True)
    parser.add_argument('--only', action='append', help='run only these fixtures (repeatable)')
    args = parser.parse_args(argv)
    catalog = json.loads(args.catalog.read_text())
    failures = []
    for name, (files, env) in select_fixtures(catalog, args.architecture).items():
        if args.only and name not in args.only:
            continue
        print('::group::smoke ' + name, flush=True)
        try:
            smoke(catalog, args.architecture, name, files, env)
        except (subprocess.CalledProcessError, ValueError) as error:
            failures.append(name + ': ' + str(error))
        print('::endgroup::', flush=True)
    for line in failures:
        print('::error::' + line)
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
