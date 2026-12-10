#!/usr/bin/env python3
"""Build small real applications with each candidate language/Node package manager."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import php_header_vex
import php_smoke_scan
import noble_header_vex
import python_smoke_scan
import upstream_acceptance

PHP_COMPOSER_JSON = '{"name":"rainbond/php-security-smoke","require":{}}\n'
# Composer 2.11.3 Locker::getContentHash parses empty objects as arrays, sorts
# relevant keys and JSON-escapes slashes. Its exact fixture hash is recorded here.
PHP_COMPOSER_LOCK = json.dumps({
    'content-hash': '934bde2136ff0ae1a6a72874c13ea61c', 'packages': [], 'packages-dev': [],
    'aliases': [], 'minimum-stability': 'stable', 'stability-flags': {},
    'prefer-stable': False, 'prefer-lowest': False, 'platform': {}, 'platform-dev': {},
    'plugin-api-version': '2.11.0'}, indent=2) + '\n'


def _header_scan_result(result, label='PHP'):
    if not isinstance(result, dict) or not isinstance(result.get('blocking'), list):
        raise ValueError(label + ' scan did not return a complete classification result')
    if result['blocking']:
        raise ValueError(label + ' image has ' + str(len(result['blocking'])) + ' unclassified HIGH/CRITICAL findings')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        classified = sum(item.get('status') == 'not_affected' for item in result['dispositions'])
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write(label + ' header assessment: `' + result['child_digest'] + '` (' + result['architecture']
                          + '), ' + str(classified) + ' exact userspace-header findings classified as not affected; '
                          'all original severities retained in the scan evidence; unclassified HIGH/CRITICAL: 0.\n')
    return result


def scan_image(scanner, image, architecture, *, header_evidence_dir=None, header_profile='php'):
    if not re.fullmatch(r'[a-z0-9./_:-]+@sha256:[a-f0-9]{64}', scanner):
        raise ValueError('smoke scanner must be pinned by SHA256')
    if header_evidence_dir is not None:
        if header_profile not in ('php', 'noble'):
            raise ValueError('unknown image header assessment profile')
        if header_profile == 'noble':
            return _header_scan_result(upstream_acceptance.scan_noble(scanner, image, architecture, header_evidence_dir), 'Noble')
        return _header_scan_result(php_header_vex.scan_image(scanner, image, architecture, header_evidence_dir, allow_derived=True), 'PHP')
    loopback = image.startswith('127.0.0.1:')
    if loopback:
        match = re.fullmatch(r'127\.0\.0\.1:([0-9]{1,5})/[a-z0-9][a-z0-9./_:-]*@sha256:[a-f0-9]{64}', image)
        if not match or not 1 <= int(match.group(1)) <= 65535:
            raise ValueError('loopback scan requires a pinned image and valid registry port')
    command = ['docker', 'run', '--rm']
    if loopback:
        # crane pushes these native candidates only to the host's anonymous
        # registry. They are absent from Docker's local image store.
        command += ['--network', 'host']
    command += ['-v', '/var/run/docker.sock:/var/run/docker.sock']
    if os.environ.get('DOCKER_CONFIG'):
        command += ['-v', os.environ['DOCKER_CONFIG'] + ':/root/.docker:ro']
    command += [scanner, 'image', '--platform', 'linux/' + architecture,
                '--exit-code', '1', '--severity', 'HIGH,CRITICAL', '--ignorefile', '/dev/null']
    if loopback:
        command += ['--image-src', 'remote']
    command += [image]
    subprocess.run(command, check=True)


def verify_http(image, architecture, timeout=60):
    container = subprocess.run(['docker', 'run', '-d', '--rm', '--platform', 'linux/' + architecture,
        '-e', 'PORT=8080', '-p', '127.0.0.1::8080', image], text=True, capture_output=True, check=True).stdout.strip()
    try:
        address = subprocess.run(['docker', 'port', container, '8080/tcp'], text=True, capture_output=True, check=True).stdout.strip()
        if not __import__('re').fullmatch(r'127\.0\.0\.1:\d+', address):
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


def select_fixtures(manifest, architecture):
    if architecture not in ("amd64", "arm64"):
        raise ValueError('unknown smoke target architecture')
    scope = manifest.get('language_architectures')
    if not isinstance(scope, dict) or set(scope) != set(manifest['languages']):
        raise ValueError('smoke requires actual language architecture inventory')
    selected = {}
    for name, fixture in fixtures(manifest['languages']).items():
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

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--lock', help='immutable source lock required for controlled Python runtime acceptance')
    parser.add_argument('--architecture', choices=['amd64', 'arm64'], required=True)
    parser.add_argument('--scanner', required=True, help='digest-pinned scanner from the dependency lock')
    parser.add_argument('--all-versions', action='store_true', help='test every manifest UI choice on its declared native architectures')
    args = parser.parse_args()
    manifest_raw = Path(args.manifest).read_bytes()
    manifest = json.loads(manifest_raw)
    all_result = None
    if args.all_versions:
        import selectable_smoke
        if not args.lock:
            raise ValueError('all-version acceptance requires its immutable source lock')
        evidence = Path(os.environ.get('CNB_SCAN_EVIDENCE_DIR', str(Path(args.manifest).resolve().parent / 'cnb-scan-evidence')))
        all_result = selectable_smoke.accept(manifest, args.architecture, args.scanner, args.lock,
                                             evidence / ('all-selectable-' + args.architecture))
    for name, (files, env) in ({} if args.all_versions else select_fixtures(manifest, args.architecture)).items():
        with tempfile.TemporaryDirectory() as tmp:
            for relative, contents in files.items():
                path = Path(tmp) / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)
            php = name == 'php'
            image = 'cnb-smoke-' + name + ':' + args.architecture
            command = ['pack', 'build', image, '--path', tmp, '--builder', manifest['images']['php_builder' if php else 'builder'],
                       '--run-image', manifest['images']['php_run' if php else 'run'], '--platform', 'linux/' + args.architecture,
                       '--env', 'BP_DEPENDENCY_MIRROR=' + manifest['dependency_mirror']]
            for key, value in env.items():
                command.extend(['--env', key + '=' + value])
            subprocess.run(command, check=True)
            # Runtime downloads are absent from the Builder filesystem. Scan the
            # finished application image to cover its actual JDK/Node/Nginx/etc.
            if php:
                evidence = Path(os.environ.get('CNB_SCAN_EVIDENCE_DIR', str(Path(args.manifest).resolve().parent / 'cnb-scan-evidence')))
                options = {'noble': True} if php_smoke_scan.shared_noble(manifest) else {}
                result = php_smoke_scan.scan_application(args.scanner, image, args.architecture,
                                                        evidence / ('application-php-' + args.architecture), **options)
                _header_scan_result(result)
            elif name == 'python':
                evidence = Path(os.environ.get('CNB_SCAN_EVIDENCE_DIR', str(Path(args.manifest).resolve().parent / 'cnb-scan-evidence')))
                upstream_acceptance.scan_python(args.scanner, image, args.architecture, manifest,
                    args.lock or Path(args.manifest).resolve().parent / 'lock.json',
                    evidence / ('application-python-' + args.architecture))
            else:
                scan_image(args.scanner, image, args.architecture)
            if name == 'python':
                # The controlled verifier has already run the exact scanned config
                # with seven checks, including the unchanged default application.
                pass
            elif name in ('nginx', 'php'):
                verify_http(image, args.architecture)
            else:
                result = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/' + args.architecture, image], text=True, capture_output=True, check=True)
                if 'cnb-smoke' not in result.stdout:
                    raise SystemExit(name + ': built image did not run successfully')
            subprocess.run(['docker', 'image', 'rm', '-f', image], check=True)
    generated=manifest.get('noble_repair',{}).get('selection_kind')=='controlled-runtime-data'
    if args.lock and Path(args.lock).is_file():
        raw_lock=Path(args.lock).read_bytes();lock=json.loads(raw_lock);generated=generated or bool(lock.get('runtime_inputs'))
    if generated and not args.all_versions:
        import runtime_matrix,release
        if not args.lock:raise ValueError('generated runtime acceptance requires its immutable lock')
        raw_lock=Path(args.lock).read_bytes();lock=json.loads(raw_lock)
        if manifest.get('lock_sha256')!=hashlib.sha256(raw_lock).hexdigest() or lock.get('snapshot')!=manifest.get('snapshot') or lock.get('scanner')!=args.scanner:raise ValueError('generated runtime acceptance lock differs')
        release.verify_preparers(lock.get('preparer_sha256'));release.verify_noble_repair(lock,manifest)
        evidence=Path(os.environ.get('CNB_SCAN_EVIDENCE_DIR',str(Path(args.manifest).resolve().parent/'cnb-scan-evidence')))
        runtime_matrix.accept(lock,manifest,args.architecture,args.scanner,evidence/('generated-runtime-'+args.architecture))
    if all_result is not None:
        if all_result.get('complete') is not True:
            raise ValueError('all-version runtime acceptance is incomplete')
        manifest['all_version_smoke'] = {args.architecture: {
            'complete': True,
            'manifest_identity_sha256': selectable_smoke.manifest_identity(manifest),
            'plan_sha256': hashlib.sha256(selectable_smoke.canonical(selectable_smoke.matrix(manifest, args.architecture))).hexdigest(),
            'input_manifest_sha256': hashlib.sha256(manifest_raw).hexdigest(),
            'supported_ui_choices': all_result['supported_ui_choices'],
            'cases': len(all_result['cases']), 'unsupported': all_result['unsupported'],
            'result_sha256': hashlib.sha256((evidence / ('all-selectable-' + args.architecture) / 'result.json').read_bytes()).hexdigest()}}
        selectable_smoke.validate_receipt(manifest, args.architecture, manifest['all_version_smoke'][args.architecture])
    manifest['smoke_architectures'] = sorted(set(manifest.get('smoke_architectures', [])) | {args.architecture})
    Path(args.manifest).write_text(json.dumps(manifest, sort_keys=True, indent=2) + '\n')


if __name__ == '__main__':
    main()
