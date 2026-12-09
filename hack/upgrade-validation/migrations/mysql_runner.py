#!/usr/bin/env python3
"""Run synthetic Core MySQL migration evidence in a disposable local container.

No image pulls, source fetches, dependency downloads or platform operations.
An unsuccessful product check still saves every phase and attempts recovery.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
from urllib.parse import urlsplit

BASELINE_SHA = 'b75eabebf676b0a7bd5ed3956ba122e199ea2f3c'
PHASES = ('seed', 'candidate-first', 'candidate-second', 'candidate-denied-index', 'candidate-recovered')
RUN_LABEL = 'io.rainbond.acceptance.mysql-run'
HEX = re.compile(r'[a-f0-9]{64}')
COMMIT = re.compile(r'[a-f0-9]{40}')
ROOT = Path(__file__).resolve().parent
DOCKER_ENDPOINT = None


class CommandFailure(RuntimeError):
    def __init__(self, exit_code):
        self.exit_code = exit_code
        super().__init__('isolated command failed; raw diagnostics withheld')


def command(arguments, *, env=None, input=None, timeout=180):
    arguments = [str(item) for item in arguments]
    if arguments and arguments[0] == 'docker' and DOCKER_ENDPOINT is not None:
        arguments = ['docker', '--host', DOCKER_ENDPOINT, *arguments[1:]]
        env = dict(os.environ) if env is None else dict(env)
        env.pop('DOCKER_CONTEXT', None)
        env.pop('DOCKER_HOST', None)
    try:
        result = subprocess.run(arguments, env=env, input=input,
                                capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise CommandFailure(-1) from None
    if result.returncode:
        raise CommandFailure(result.returncode)
    return result.stdout.strip()


def git(source, *arguments):
    # Local object reads only; ignore hooks, global aliases and external pagers.
    return command(['git', '--no-replace-objects', '-c', 'core.hooksPath=/dev/null', '-c', 'core.pager=cat', '-C', source, *arguments])


def pin_local_docker(environment=None):
    """Resolve local configuration before connecting, then freeze every Docker call."""
    global DOCKER_ENDPOINT
    DOCKER_ENDPOINT = None
    environment = os.environ if environment is None else environment
    if environment.get('DOCKER_CONTEXT') or not environment.get('DOCKER_HOST'):
        context = environment.get('DOCKER_CONTEXT') or command(['docker', 'context', 'show'])
        records = json.loads(command(['docker', 'context', 'inspect', context]))
        endpoint = records[0]['Endpoints']['docker']['Host']
    else:
        endpoint = environment['DOCKER_HOST']
    parsed = urlsplit(endpoint)
    local = (parsed.scheme == 'unix' and not parsed.netloc and parsed.path.startswith('/')) or (
        parsed.scheme == 'tcp' and parsed.hostname in ('localhost', '127.0.0.1', '::1') and parsed.port is not None)
    if not local or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError('only a local Unix or loopback Docker endpoint is supported')
    DOCKER_ENDPOINT = endpoint
    return endpoint


def validate_image_reference(value):
    if not re.fullmatch(r'(?:[a-z0-9][a-z0-9./:_-]*@)?sha256:[a-f0-9]{64}', value):
        raise ValueError('a complete cached MySQL sha256 reference is required')
    return value


def prepare_output(output):
    if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        raise ValueError('output must be an empty directory')
    output.mkdir(parents=True, exist_ok=True, mode=0o700)


def candidate_identity(source, selected=None):
    if selected is not None and not COMMIT.fullmatch(selected):
        raise ValueError('candidate SHA must be a complete commit SHA')
    source = source.resolve()
    top = git(source, 'rev-parse', '--show-toplevel')
    head = git(source, 'rev-parse', 'HEAD')
    dirty = git(source, 'status', '--porcelain', '--untracked-files=all')
    if Path(top).resolve() != source or not COMMIT.fullmatch(head) or dirty:
        raise ValueError('candidate must be a clean Git checkout at a full commit SHA')
    if git(source, 'rev-parse', BASELINE_SHA + '^{commit}') != BASELINE_SHA:
        raise ValueError('the fixed official 6.12 commit must already exist locally')
    if selected is not None:
        if git(source, 'rev-parse', selected + '^{commit}') != selected:
            raise ValueError('candidate commit must already exist locally')
        return selected
    return head


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_receipt(candidate, image_id, probe_hash):
    return {'kind': 'rainbond-upgrade-mysql-evidence-v1', 'database_only': True,
            'platform_deployed': False, 'baseline_sha': BASELINE_SHA, 'candidate_sha': candidate,
            'mysql_image_id': image_id, 'probe_sha256': probe_hash, 'results': [],
            'checks': {}, 'complete': False, 'dedicated_resources_removed': False}


def healthy(value):
    return (value.get('startup_succeeded') is True and value.get('collection_succeeded') is not False
            and value.get('required_schema_complete') is True and value.get('build_strategy_present') is True
            and value.get('unique_index_unique') is True
            and value.get('unique_index_columns') == 'lang,version,build_strategy'
            and type(value.get('row_count')) is int and value['row_count'] > 0
            and value.get('duplicate_groups') == 0 and value.get('custom_policy_preserved') is True
            and bool(HEX.fullmatch(value.get('policy_sha256', ''))))


def evaluate(phases, candidate):
    seed, first, second, denied, recovered = (phases.get(name, {}) for name in PHASES)
    identity = all(value.get('source_sha') == (BASELINE_SHA if phase == 'seed' else candidate)
                   and value.get('database_only') is True and value.get('platform_deployed') is False
                   and value.get('database') == 'mysql' for phase, value in ((name, phases.get(name, {})) for name in PHASES))
    same = lambda left, right: bool(left.get('policy_sha256')) and all(
        left.get(field) == right.get(field) for field in ('policy_sha256', 'row_count', 'custom_policy_preserved'))
    return {'all_phase_identities_match': identity,
            'baseline_schema_and_policy': healthy(seed),
            'candidate_schema_and_policy': healthy(first),
            'repeat_startup_preserves_policy': healthy(second) and same(first, second),
            'ddl_denial_blocks_startup': denied.get('startup_succeeded') is False
                and denied.get('required_schema_complete') is False and denied.get('build_strategy_present') is True,
            'denied_startup_did_not_write_seeds': denied.get('duplicate_groups') == 0 and same(second, denied),
            'permission_recovery_preserves_policy': healthy(recovered) and same(second, recovered)}


def readiness_command(container):
    return ['docker', 'exec', container, 'sh', '-c',
            'MYSQL_PWD="$(cat /run/secrets/mysql-password)" exec mysql --protocol=TCP '
            '--host=127.0.0.1 --user=root --database=acceptance_region '
            '--batch --skip-column-names --execute "SELECT 1"']


def inspect_resource(kind, name):
    return json.loads(command(['docker', kind, 'inspect', name]))[0]


def remove_owned(kind, name, run_id):
    try:
        resource = inspect_resource(kind, name)
        labels = resource.get('Config', {}).get('Labels', {}) if kind == 'container' else resource.get('Labels', {})
        if not isinstance(labels, dict) or labels.get(RUN_LABEL) != run_id:
            return False
        command(['docker', kind, 'rm', *(['-f'] if kind == 'container' else []), name])
        return True
    except (CommandFailure, ValueError, KeyError, IndexError):
        return False


def archive_source(source, commit, temporary, name):
    archive = temporary / (name + '.tar')
    git(source, 'archive', '--format=tar', '--output=' + str(archive), commit)
    destination = temporary / name
    destination.mkdir()
    with tarfile.open(archive) as contents:
        contents.extractall(destination, filter='data')
    archive.unlink()
    return destination


def mysql_sql(container, statement):
    # The SQL, including the random temporary credential, travels on stdin only.
    command(['docker', 'exec', '-i', container, 'sh', '-c',
             'MYSQL_PWD="$(cat /run/secrets/mysql-password)" exec mysql --protocol=TCP '
             '--host=127.0.0.1 --user=root --database=acceptance_region'], input=statement, timeout=30)


def probe_phase(binary, environment, phase, commit, output):
    env = dict(environment, ACCEPTANCE_PHASE=phase, ACCEPTANCE_SOURCE_SHA=commit,
               ACCEPTANCE_LIMITED_DB='true' if phase == 'candidate-denied-index' else 'false')
    result = {'phase': phase, 'exit_code': -1}
    measured = {}
    try:
        raw = command([binary], env=env, timeout=180)
        measured = json.loads(raw)
        # Persist only the fixed public probe schema, never arbitrary subprocess output.
        allowed = {'database_only', 'platform_deployed', 'database', 'source_sha', 'phase',
                   'startup_succeeded', 'collection_succeeded', 'required_schema_complete',
                   'build_strategy_present', 'unique_index_columns', 'unique_index_unique',
                   'row_count', 'duplicate_groups', 'custom_policy_preserved', 'policy_sha256'}
        if not isinstance(measured, dict) or set(measured) != allowed:
            raise ValueError('unexpected probe schema')
        if measured['source_sha'] != commit or measured['phase'] != phase:
            raise ValueError('probe source or phase differs')
        if any(type(measured[key]) is not bool for key in allowed - {
                'database', 'source_sha', 'phase', 'unique_index_columns', 'row_count', 'duplicate_groups', 'policy_sha256'}):
            raise ValueError('unexpected probe booleans')
        if measured['unique_index_columns'] not in ('', 'lang,version,build_strategy') or measured['database'] != 'mysql':
            raise ValueError('unexpected schema metadata')
        if any(type(measured[key]) is not int for key in ('row_count', 'duplicate_groups')) or not HEX.fullmatch(measured['policy_sha256']):
            raise ValueError('unexpected probe counts or hash')
        path = output / (phase + '.json')
        write_json(path, measured)
        result.update(exit_code=0, evidence=path.name, sha256=sha256(path))
    except CommandFailure as error:
        result['exit_code'] = error.exit_code
        measured = {}
    except (ValueError, TypeError, KeyError):
        measured = {}
    return result, measured


def execute(options):
    source = options.candidate_source.resolve()
    image_ref = validate_image_reference(options.mysql_image)
    candidate = candidate_identity(source, options.candidate_sha)
    pin_local_docker()
    output = options.output.absolute()
    prepare_output(output)
    image = json.loads(command(['docker', 'image', 'inspect', image_ref]))[0]
    if not re.fullmatch('sha256:[a-f0-9]{64}', image.get('Id', '')):
        raise ValueError('cached MySQL image identity missing')
    if image_ref.startswith('sha256:') and image['Id'] != image_ref:
        raise ValueError('cached MySQL image differs from requested ID')
    receipt = make_receipt(candidate, image['Id'], sha256(ROOT / 'probe.go'))
    receipt['local_docker_endpoint_verified'] = True
    receipt['mysql_repository_digests'] = [digest for digest in image.get('RepoDigests', [])
                                            if re.fullmatch(r'[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}', digest)]
    receipt['mysql_architecture'] = image.get('Architecture')
    phases = {}
    stage = 'prepare'
    run_id = secrets.token_hex(12)
    container = 'rainbond-mysql-acceptance-' + run_id
    volume = container + '-data'
    container_created = volume_created = False
    with tempfile.TemporaryDirectory(prefix='rainbond-mysql-acceptance-') as directory:
        temporary = Path(directory)
        try:
            stage = 'compile'
            environment = dict(os.environ, GOPROXY='off', GOSUMDB='off', GOTOOLCHAIN='local',
                               GOWORK='off', GOENV='off', GOFLAGS='-mod=readonly -p=2')
            binaries = {}
            for name, commit in (('baseline', BASELINE_SHA), ('candidate', candidate)):
                checkout = archive_source(source, commit, temporary, name)
                binary = temporary / (name + '-probe')
                command([options.go, '-C', checkout, 'build', '-mod=readonly', '-o', binary, ROOT / 'probe.go'],
                        env=environment, timeout=600)
                binaries[name] = binary
            stage = 'container'
            password = secrets.token_hex(32)
            secret_file = temporary / 'mysql-password'
            descriptor = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'w') as secret:
                secret.write(password)
            command(['docker', 'volume', 'create', '--label', RUN_LABEL + '=' + run_id, volume])
            volume_created = True
            # Mark attempted creation so a partially created labelled container is cleaned up too.
            container_created = True
            command(['docker', 'run', '--pull=never', '-d', '--name', container,
                     '--label', RUN_LABEL + '=' + run_id, '-p', '127.0.0.1::3306',
                     '-v', volume + ':/var/lib/mysql', '-v', str(secret_file) + ':/run/secrets/mysql-password:ro',
                     '-e', 'MYSQL_ROOT_PASSWORD_FILE=/run/secrets/mysql-password', '-e', 'MYSQL_ROOT_HOST=%',
                     '-e', 'MYSQL_DATABASE=acceptance_region', image['Id']])
            ports = inspect_resource('container', container)['NetworkSettings']['Ports']['3306/tcp']
            if len(ports) != 1 or ports[0].get('HostIp') != '127.0.0.1' or not ports[0].get('HostPort', '').isdigit():
                raise ValueError('dedicated loopback database port required')
            stage = 'readiness'
            deadline = time.monotonic() + 180
            while True:
                try:
                    if command(readiness_command(container), timeout=10) == '1':
                        break
                except CommandFailure:
                    pass
                if time.monotonic() >= deadline:
                    raise CommandFailure(-1)
                time.sleep(2)
            environment.update(ACCEPTANCE_ISOLATED_DB='true', ACCEPTANCE_DB_PORT=ports[0]['HostPort'],
                               ACCEPTANCE_DB_CREDENTIAL_FILE=str(secret_file))
            for phase in PHASES:
                stage = phase
                if phase == 'candidate-denied-index':
                    # password is generated hex, never user-controlled SQL or a command argument.
                    mysql_sql(container, 'ALTER TABLE enterprise_language_version DROP INDEX lang_version_unique; '
                              "CREATE USER 'acceptance_limited'@'%' IDENTIFIED BY '" + password + "'; "
                              "GRANT SELECT,INSERT,UPDATE,DELETE ON acceptance_region.* TO 'acceptance_limited'@'%';")
                name = 'baseline' if phase == 'seed' else 'candidate'
                commit = BASELINE_SHA if phase == 'seed' else candidate
                result, measured = probe_phase(binaries[name], environment, phase, commit, output)
                receipt['results'].append(result)
                if measured:
                    phases[phase] = measured
            receipt['checks'] = evaluate(phases, candidate)
        except (CommandFailure, ValueError, OSError, KeyError, IndexError, tarfile.TarError) as error:
            receipt['failure_stage'] = stage
            receipt['failure_exit_code'] = error.exit_code if isinstance(error, CommandFailure) else -1
            # Even infrastructure/probe failure after injection must attempt root recovery.
            if stage == 'candidate-denied-index' and 'candidate-recovered' not in phases and 'candidate' in binaries:
                result, measured = probe_phase(binaries['candidate'], environment, 'candidate-recovered', candidate, output)
                receipt['results'].append(result)
                if measured:
                    phases['candidate-recovered'] = measured
            receipt['checks'] = evaluate(phases, candidate)
        finally:
            removed_container = remove_owned('container', container, run_id) if container_created else True
            removed_volume = remove_owned('volume', volume, run_id) if volume_created else True
            receipt['dedicated_resources_removed'] = removed_container and removed_volume
            receipt['complete'] = bool(receipt['checks']) and all(receipt['checks'].values()) and receipt['dedicated_resources_removed']
            write_json(output / 'mysql-receipt.json', receipt)
    return 0 if receipt['complete'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-source', type=Path, required=True)
    parser.add_argument('--candidate-sha', help='Optional full locally available commit to archive; source checkout remains unchanged')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--mysql-image', required=True, help='Full cached image ID or repository@sha256 reference')
    parser.add_argument('--go', default=shutil.which('go') or 'go')
    options = parser.parse_args()
    try:
        return execute(options)
    except (CommandFailure, ValueError, OSError, KeyError, IndexError):
        print('Database acceptance could not start; raw diagnostics withheld.', file=__import__('sys').stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
