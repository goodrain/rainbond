"""Test every published UI runtime choice without changing runtime selection policy."""
import copy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

import inventory
import upstream_acceptance as upstream

MARKER = 'cnb-smoke-runtime:'
SELECTORS = {'java': 'BP_JVM_VERSION', 'golang': 'BP_GO_VERSION', 'python': 'BP_CPYTHON_VERSION',
             'dotnet': 'BP_DOTNET_FRAMEWORK_VERSION', 'php': 'BP_PHP_VERSION', 'nodejs': 'BP_NODE_VERSION'}
FIXTURES = {'java': ('java',), 'golang': ('go',), 'python': ('python',), 'dotnet': ('dotnet',),
            'php': ('php',), 'nodejs': ('npm', 'pnpm', 'yarn', 'nginx')}
PHP_NOBLE_FIXTURES = {'php-nginx': 'nginx', 'php-httpd': 'httpd',
                      'php-server': 'php-server', 'php-procfile': 'php-server'}
IDS = {'java': ('jre', 'jdk'), 'golang': ('go', 'golang'), 'python': ('python', 'cpython'),
       'dotnet': ('dotnet-core-aspnet-runtime', 'dotnet-runtime', 'dotnet-core-runtime', 'aspnetcore', 'dotnet-aspnetcore-runtime'),
       'php': ('php', 'php-dist'), 'nodejs': ('node', 'nodejs')}
PROVIDERS = {'golang': {'paketo-buildpacks/go-dist', 'paketo-buildpacks/go'},
             'python': {'paketo-buildpacks/cpython'}, 'nodejs': {'paketo-buildpacks/node-engine'},
             'php': {'paketo-buildpacks/php-dist'}}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode() + b'\n'


def manifest_identity(manifest):
    native = {'smoke_architectures', 'buildkit_smoke', 'all_version_smoke'}
    return hashlib.sha256(canonical({k: v for k, v in manifest.items() if k not in native})).hexdigest()


def numeric(value):
    match = re.match(r'\d+(?:\.\d+)*', value)
    if not match:
        raise ValueError('runtime metadata version must be numeric')
    return tuple(map(int, match.group().split('.')))


def sdk_rows(manifest, language, selected, architecture):
    rows = [r for r in manifest['artifacts'] if r['id'] in IDS[language]
            and architecture in r['architectures']
            and inventory._version(r['version'], language) == selected
            and (language not in PROVIDERS or r['buildpack'].rsplit('@', 1)[0] in PROVIDERS[language])]
    # Console fixtures execute a JRE/ASP.NET runtime, rather than the build SDK.
    for ident in IDS[language]:
        chosen = [r for r in rows if r['id'] == ident]
        if chosen:
            rows = chosen
            break
    if not rows or len({r['buildpack'] for r in rows}) != 1:
        raise ValueError('missing or ambiguous native SDK for UI choice: ' + language + '/' + selected)
    versions = {r['version'] for r in rows}
    highest = max(map(numeric, versions))
    finalists = [v for v in versions if numeric(v) == highest]
    if len(finalists) != 1:
        raise ValueError('ambiguous exact SDK release metadata')
    version = finalists[0]
    return version, [copy.deepcopy(r) for r in rows if r['version'] == version]


def matrix(manifest, architecture):
    from php_smoke_scan import shared_noble
    if architecture not in ('amd64', 'arm64') or set(manifest.get('languages', {})) != set(FIXTURES):
        raise ValueError('complete language inventory and native architecture required')
    scope = manifest.get('language_architectures', {})
    if set(scope) != set(manifest['languages']):
        raise ValueError('actual language architecture inventory required')
    cases, unsupported = [], []
    for language, values in manifest['languages'].items():
        supported = scope[language]
        if (not values or not isinstance(supported, list) or not supported
                or len(set(supported)) != len(supported) or set(supported) - {'amd64', 'arm64'}
                or len({v['version'] for v in values}) != len(values)
                or sum(v.get('default') is True for v in values) != 1):
            raise ValueError('incomplete or duplicate language choices: ' + language)
        for choice in values:
            version = choice['version']
            if not isinstance(version, str) or not re.fullmatch(r'\d+(?:\.\d+)*', version):
                raise ValueError('unsafe UI runtime coordinate')
            if architecture not in supported:
                unsupported.append({'language': language, 'requested_version': version,
                                    'architecture': architecture, 'status': 'unsupported',
                                    'supported_architectures': supported})
                continue
            for image in ('php_builder', 'php_run') if language == 'php' else ('builder', 'run'):
                if architecture not in manifest.get('image_architectures', {}).get(image, []):
                    raise ValueError('declared language lacks its native Builder/Run: ' + language)
            exact, artifacts = sdk_rows(manifest, language, version, architecture)
            fixtures = PHP_NOBLE_FIXTURES if language == 'php' and shared_noble(manifest) else FIXTURES[language]
            for fixture in fixtures:
                case = {'language': language, 'requested_version': version, 'fixture': fixture,
                              'default': choice['default'], 'architecture': architecture,
                              'sdk_version': exact, 'artifacts': artifacts}
                if fixture == 'nginx':
                    web = [r for r in manifest['artifacts'] if r['id'] == 'nginx'
                           and architecture in r['architectures']
                           and r['buildpack'].rsplit('@', 1)[0] == 'paketo-buildpacks/nginx']
                    if not web:
                        raise ValueError('actual Nginx runtime inventory required for the existing Node web fixture')
                    case['web_sdk_version'] = max({r['version'] for r in web}, key=numeric)
                    case['web_artifacts'] = [copy.deepcopy(r) for r in web if r['version'] == case['web_sdk_version']]
                cases.append(case)
    if not cases:
        raise ValueError('no supported UI choices for this architecture')
    return {'cases': cases, 'unsupported': unsupported}


def render(manifest, case):
    from smoke import fixtures
    languages = copy.deepcopy(manifest['languages'])
    for row in languages[case['language']]:
        row['default'] = row['version'] == case['requested_version']
    language = case['language']
    fixture = 'php' if language == 'php' and case['fixture'] in PHP_NOBLE_FIXTURES else case['fixture']
    files, env = fixtures(languages)[fixture]
    if language == 'java':
        files['src/main/java/Main.java'] = '''public class Main { public static void main(String[] args) {
System.out.println("cnb-smoke");
System.out.println("cnb-smoke-runtime:{\\"version\\":\\"" + System.getProperty("java.runtime.version") + "\\",\\"architecture\\":\\"" + System.getProperty("os.arch") + "\\"}");
} }'''
    elif language == 'golang':
        files['main.go'] = 'package main\nimport("encoding/json";"fmt";"runtime")\nfunc main(){b,_:=json.Marshal(map[string]string{"version":runtime.Version(),"architecture":runtime.GOARCH});fmt.Println("cnb-smoke");fmt.Println("cnb-smoke-runtime:"+string(b))}\n'
    elif language == 'dotnet':
        files['Program.cs'] = 'System.Console.WriteLine("cnb-smoke");System.Console.WriteLine("cnb-smoke-runtime:"+System.Text.Json.JsonSerializer.Serialize(new {version=System.Environment.Version.ToString(),architecture=System.Runtime.InteropServices.RuntimeInformation.ProcessArchitecture.ToString()}));\n'
    elif language == 'php':
        files['index.php'] = '<?php echo "cnb-smoke\\n";echo "cnb-smoke-runtime:".json_encode(["version"=>PHP_VERSION,"architecture"=>php_uname("m")]);'
        if case['fixture'] in PHP_NOBLE_FIXTURES:
            env['BP_PHP_SERVER'] = PHP_NOBLE_FIXTURES[case['fixture']]
            if case['fixture'] == 'php-procfile':
                files['Procfile'] = 'web: php index.php\n'
    elif language == 'nodejs':
        js = 'JSON.stringify({version:process.versions.node,architecture:process.arch})'
        if case['fixture'] == 'nginx':
            files['build.js'] = 'const fs=require("fs");fs.mkdirSync("dist",{recursive:true});fs.writeFileSync("dist/index.html","cnb-smoke\\ncnb-smoke-runtime:"+' + js + ');'
        else:
            files['index.js'] = 'console.log("cnb-smoke");console.log("cnb-smoke-runtime:"+' + js + ');'
    return files, env


def validate_runtime(case, value, architecture):
    if not isinstance(value, dict) or not isinstance(value.get('version'), str):
        raise ValueError('structured actual runtime version required')
    aliases = {'x64': 'amd64', 'x86_64': 'amd64', 'amd64': 'amd64', 'arm64': 'arm64', 'aarch64': 'arm64'}
    if aliases.get(str(value.get('architecture', '')).lower()) != architecture:
        raise ValueError('actual runtime architecture differs from native image')
    raw = value['version']; version = raw.removeprefix('go') if case['language'] == 'golang' else raw
    if case['language'] == 'java':
        if '-ea' in raw or not re.fullmatch(r'\d+(?:\.\d+)*(?:_\d+)?(?:[-+][A-Za-z0-9.+-]+)?', raw):
            raise ValueError('unreviewed JVM runtime version format')
        legacy = re.fullmatch(r'1\.8\.0_(\d+)(?:-b\d+)?', raw)
        actual = (8, 0, int(legacy[1])) if legacy else numeric(raw)
        expected = numeric(case['sdk_version'])
        matches = actual[:len(expected)] == expected
    else:
        matches = version == case['sdk_version']
    if not matches:
        raise ValueError('actual runtime differs from the exact selected native SDK: ' + case['language'])
    return {**value, 'metadata_version': case['sdk_version'], 'metadata_match': True}


def verify_inputs(manifest, architecture, scanner, lock_path):
    import release
    upstream.native(architecture)
    if not isinstance(scanner, str) or not upstream.PIN.fullmatch(scanner):
        raise ValueError('immutable scanner required')
    if any(not upstream.PIN.fullmatch(str(manifest.get('images', {}).get(k, '')))
           for k in ('builder', 'run', 'php_builder', 'php_run')):
        raise ValueError('immutable Builder/Run inputs required')
    raw = upstream.evidence.bounded_file(lock_path); lock = json.loads(raw)
    source = copy.deepcopy(lock); snapshot = source.pop('snapshot', None)
    if (snapshot != release.snapshot_id(source) or snapshot != manifest.get('snapshot')
            or hashlib.sha256(raw).hexdigest() != manifest.get('lock_sha256')
            or scanner != lock.get('scanner') or lock.get('release') != manifest.get('release')
            or lock.get('sources') != manifest.get('sources')):
        raise ValueError('all-version acceptance requires the complete immutable source lock')
    inventory.validate_manifest(manifest, require_complete=True)
    release.verify_preparers(lock.get('preparer_sha256')); release.verify_noble_repair(lock, manifest)
    return lock


def call(command):
    result = subprocess.run([str(v) for v in command], capture_output=True, text=True, timeout=1800)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command, output=result.stdout, stderr=result.stderr)
    return result.stdout


def scan_case(scanner, image, config, architecture, manifest, lock_path, case, output):
    from smoke import _header_scan_result, php_smoke_scan, scan_image
    if case['language'] == 'php':
        options = {'noble': True} if php_smoke_scan.shared_noble(manifest) else {}
        return _header_scan_result(php_smoke_scan.scan_application(scanner, image, architecture, output / 'scan', **options))
    if case['language'] == 'python':
        if case['default']:
            return upstream.scan_python(scanner, image, architecture, manifest, lock_path, output / 'scan')
        # A different SDK inherits no default-SDK dispositions. Reuse the
        # existing fresh strict raw scanner and offline Python runtime policy.
        scan_dir = output / 'scan'; scan_dir.mkdir()
        code, raw = upstream.scan_raw(scanner, config, architecture, scan_dir / 'trivy-raw.json')
        _, blocking = upstream.raw_findings(raw, config, architecture, references=(config,))
        (scan_dir / 'classification.json').write_bytes(canonical({
            'config_digest': config, 'raw_file_sha256': hashlib.sha256(raw).hexdigest(),
            'dispositions': [], 'blocking': blocking, 'strict_clean': code == 0 and not blocking,
            'requested_version': case['requested_version'], 'sdk_artifacts': case['artifacts']}))
        if code or blocking:
            raise ValueError('nondefault Python has unresolved HIGH/CRITICAL findings')
        accepted = upstream.runtime(config, architecture, case['requested_version'])
        if (scan_dir / 'trivy-raw.json').read_bytes() != raw:
            raise ValueError('original Python raw scan bytes changed')
        (scan_dir / 'runtime.json').write_bytes(canonical(accepted))
        return accepted
    return scan_image(scanner, config, architecture)


def parse_runtime(raw):
    lines = [line[len(MARKER):] for line in raw.splitlines() if line.startswith(MARKER)]
    if len(lines) != 1:
        raise ValueError('one actual runtime evidence marker required')
    return json.loads(lines[0])


def validate_receipt(manifest, architecture, value):
    plan = matrix(manifest, architecture)
    expected = {'complete': True, 'cases': len(plan['cases']), 'unsupported': plan['unsupported'],
                'manifest_identity_sha256': manifest_identity(manifest),
                'supported_ui_choices': len({(c['language'], c['requested_version']) for c in plan['cases']}),
                'plan_sha256': hashlib.sha256(canonical(plan)).hexdigest()}
    if (not isinstance(value, dict) or value.get('complete') is not True
            or any(type(value.get(k)) is not int for k in ('cases', 'supported_ui_choices'))
            or any(value.get(k) != v for k, v in expected.items())
            or any(not re.fullmatch(r'[a-f0-9]{64}', str(value.get(k, '')))
                   for k in ('input_manifest_sha256', 'result_sha256'))):
        raise ValueError('all-version receipt differs from the actual manifest choices or architecture')
    return value


def accept(manifest, architecture, scanner, lock_path, output, execute=call):
    from smoke import verify_http
    lock = verify_inputs(manifest, architecture, scanner, lock_path)
    plan = matrix(manifest, architecture)
    output = Path(output); output.mkdir(parents=True, exist_ok=False)
    (output / 'plan.json').write_bytes(canonical(plan))
    result = {'schema_version': 1, 'kind': 'all-selectable-runtime-native-acceptance', 'complete': False,
              'architecture': architecture, 'manifest_canonical_sha256': hashlib.sha256(canonical(manifest)).hexdigest(),
              'manifest_identity_sha256': manifest_identity(manifest),
              'snapshot': manifest.get('snapshot'), 'lock_sha256': manifest.get('lock_sha256'),
              'unsupported': plan['unsupported'], 'cases': []}
    for case in plan['cases']:
        row = {**case, 'status': 'pending'}
        directory = output / (case['fixture'] + '-' + case['requested_version']); directory.mkdir()
        image = 'cnb-smoke-' + case['fixture'] + ':' + architecture
        if case['fixture'] in PHP_NOBLE_FIXTURES:
            image += '-' + case['requested_version']
        phase = 'build'
        try:
            with tempfile.TemporaryDirectory(prefix='selectable-runtime-') as temp:
                files, environment = render(manifest, case)
                for name, body in files.items():
                    p = Path(temp) / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(body)
                row['selection_environment'] = environment
                php = case['language'] == 'php'
                command = ['pack', 'build', image, '--path', temp, '--builder', manifest['images']['php_builder' if php else 'builder'],
                           '--run-image', manifest['images']['php_run' if php else 'run'], '--platform', 'linux/' + architecture,
                           '--env', 'BP_DEPENDENCY_MIRROR=' + manifest['dependency_mirror']]
                for name, value in environment.items(): command += ['--env', name + '=' + value]
                (directory / 'build.log').write_text(execute(command))
            phase = 'scan'
            inspected = json.loads(execute(['docker', 'image', 'inspect', image]))
            if (len(inspected) != 1 or inspected[0].get('Os') != 'linux' or inspected[0].get('Architecture') != architecture
                    or not upstream.DIGEST.fullmatch(str(inspected[0].get('Id', '')))):
                raise ValueError('actual native application config identity required')
            config = inspected[0]['Id']; row['config_digest'] = config
            scan_case(scanner, image, config, architecture, manifest, lock_path, case, directory)
            phase = 'runtime'
            if case['fixture'] in ('php', 'nginx', 'php-nginx', 'php-httpd', 'php-server'):
                raw = verify_http(config, architecture).decode()
                row['runtime_stage'] = 'build-runtime-served-over-HTTP' if case['fixture'] == 'nginx' else 'HTTP-runtime'
            else:
                command = ['docker', 'run', '--rm', '--platform', 'linux/' + architecture, '--network', 'none',
                           '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges']
                if case['language'] == 'python':
                    command += ['--entrypoint', '/cnb/lifecycle/launcher', config, '--', 'python', '-c',
                                'import json,platform;print("cnb-smoke-runtime:"+json.dumps({"version":platform.python_version(),"architecture":platform.machine()}))']
                else: command += [config]
                raw = execute(command); row['runtime_stage'] = 'launch-runtime'
            (directory / 'runtime.log').write_text(raw)
            row['runtime'] = validate_runtime(case, parse_runtime(raw), architecture)
            if case['fixture'] == 'nginx':
                web = execute(['docker', 'run', '--rm', '--platform', 'linux/' + architecture,
                               '--network', 'none', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                               '--entrypoint', '/cnb/lifecycle/launcher', config, '--',
                               'sh', '-c', 'nginx -v 2>&1']).strip()
                (directory / 'web-runtime.log').write_text(web)
                if web != 'nginx version: nginx/' + case['web_sdk_version']:
                    raise ValueError('actual Nginx runtime differs from native SDK inventory')
                row['web_runtime'] = {'version': case['web_sdk_version'], 'raw': web}
            row.update(status='passed', strict_scan_before_runtime=True)
        except Exception as error:
            row.update(status='failed', failed_phase=phase, error_type=type(error).__name__, error=str(error))
            if isinstance(error, subprocess.CalledProcessError):
                (directory / (phase + '-failure.log')).write_text((error.stdout or '') + (error.stderr or ''))
        finally:
            try: execute(['docker', 'image', 'rm', '-f', image])
            except Exception as error: row['cleanup_error_type'] = type(error).__name__
        result['cases'].append(row)
        (output / 'result.json').write_bytes(canonical(result))
    versions_complete = all(r['status'] == 'passed' for r in result['cases'])
    result['supported_ui_choices'] = len({(r['language'], r['requested_version']) for r in result['cases']})
    result['version_cases_complete'] = versions_complete
    (output / 'result.json').write_bytes(canonical(result))
    if not versions_complete:
        raise ValueError('all-selectable runtime acceptance failed; inspect per-case evidence')
    if lock.get('runtime_inputs'):
        import runtime_matrix
        # Keep the existing physical inventory and cold/warm checks, extending
        # their test scope to all published Node choices. A failure leaves this
        # receipt incomplete and cannot mark the architecture smoke successful.
        result['generated_runtime'] = runtime_matrix.accept(lock, manifest, architecture, scanner,
            output / 'generated-runtime', all_versions=True)
    result['complete'] = True
    (output / 'result.json').write_bytes(canonical(result))
    return result
