"""Read one fixed failed relay job; emit only strict safe fields, never raw logs."""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

REPOSITORY = 'goodrain/rainbond'
RUN = 47894450814
ATTEMPT = 1
JOB = 146893661169
SOURCE = 'c1a088f3183bc868ae184a6c73532211f135862d'
WORKFLOW = '.github/workflows/cnb-new124-continuation.yml'
BRANCH = 'refs/heads/codex/relay-log-c-20261207'
MAX_API = 1024 * 1024
MAX_LOG = 8 * 1024 * 1024
PHASES = set(('source_verify tool_download ssh_bootstrap ssh_connect server_raw_plan gha_raw_fetch disk_preflight tosutil_handoff crane_handoff artifact_handoff ssh_data_transfer server_verify raw_publication server_pack package_publication tos_stat tos_server_copy tos_put tos_authenticated_readback tos_public_readback raw_metadata_publication ready_metadata').split())
OPERATIONS = set(('source input lease client-info crane-info reserve-client reserve-crane client-gate plan reserve complete quit transport handoff artifact_identity internal').split())
# Fixed enum labels from the unchanged current artifact receiver, not raw error text.
OPERATIONS |= {'disk', 'deadline', 'range_response', 'range_request', 'zip_sha256', 'zip_members', 'file_sha256', 'prefix_sha256', 'upload', 'receipt', 'budget', 'artifact_capacity', 'url_window'}
STAGES = {'server_preparation_failed', 'server_relay_failed', 'relay_tool_failed', 'artifact_handoff_failed', 'ssh_ack_timeout', 'ssh_handoff_failed', 'python_relay_control_exit'}
ERRORS = {'ValueError', 'HTTPError', 'URLError', 'TimeoutError', 'OSError', 'SSLError', 'KeyError', 'TypeError', 'AssertionError', 'ConnectionError', 'RemoteDisconnected', 'IncompleteRead', 'BrokenPipeError', 'PermissionError', 'FileNotFoundError', 'OtherError'}
FUNCTIONS = {'plan', 'inspect_object', 'open_public', '_fetch', 'read', 'validate_plan', 'load', 'candidates', '_write', 'require', '_response', '_https', '_public_open'}


class ReaderFailure(Exception):
    def __init__(self, stage, status=None):
        self.stage, self.status = stage, status
        super().__init__('fixed relay log reader failed')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def require(condition, stage):
    if not condition:
        raise ReaderFailure(stage)


def api(path, token, opener):
    # Caller paths are fixed constants, never URLs supplied by metadata or logs.
    request = urllib.request.Request('https://api.github.com/repos/' + REPOSITORY + path,
        headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json', 'User-Agent': 'fixed-relay-log-reader'})
    try:
        return opener.open(request, timeout=30)
    except urllib.error.HTTPError as error:
        if error.code == 302:
            return error
        status = error.code
        error.close()
        raise ReaderFailure('api_http', status) from None


def api_json(path, token, opener):
    with api(path, token, opener) as response:
        require(response.status == 200, 'api_status')
        raw = response.read(MAX_API + 1)
        require(len(raw) <= MAX_API, 'api_size')
        return json.loads(raw)


def verify_identity(run, job):
    require(run.get('id') == RUN and run.get('run_attempt') == ATTEMPT
        and run.get('head_sha') == SOURCE and run.get('path') == WORKFLOW
        and run.get('repository', {}).get('full_name') == REPOSITORY
        and run.get('head_repository', {}).get('full_name') == REPOSITORY
        and run.get('status') == 'completed' and run.get('conclusion') == 'failure', 'run_identity')
    require(job.get('id') == JOB and job.get('run_id') == RUN and job.get('run_attempt') == ATTEMPT
        and job.get('head_sha') == SOURCE and job.get('name') == 'dependencies-amd64'
        and job.get('status') == 'completed' and job.get('conclusion') == 'failure', 'job_identity')


def safe_redirect(location):
    try:
        value = urllib.parse.urlsplit(location)
        return (value.scheme == 'https' and value.hostname is not None
            and value.hostname.endswith('.blob.core.windows.net') and value.port in (None, 443)
            and value.username is None and value.password is None and not value.fragment
            and not any(char.isspace() for char in location))
    except ValueError:
        return False


def read_log(token, authenticated, anonymous):
    with api('/actions/jobs/' + str(JOB) + '/logs', token, authenticated) as response:
        require(response.status == 302, 'log_redirect_status')
        location = response.headers.get('Location', '')
        require(safe_redirect(location), 'log_redirect_host')
    # A separate opener and fresh request ensure no API authorization is forwarded.
    with anonymous.open(urllib.request.Request(location), timeout=30) as response:
        require(response.status == 200, 'log_download_status')
        raw = response.read(MAX_LOG + 1)
        require(len(raw) <= MAX_LOG and not raw.startswith(b'PK\x03\x04'), 'log_size_or_format')
        return raw.decode('utf-8', 'replace')


def projection(text):
    completed, started, failures, sites = [], [], [], []
    for line in text.splitlines():
        if len(line) > 65536:
            continue
        pos = line.find('{')
        if pos < 0:
            continue
        try:
            value = json.loads(line[pos:])
        except ValueError:
            continue
        if type(value) is not dict:
            continue
        phase, state = value.get('phase'), value.get('state')
        if type(phase) is str and phase in PHASES and state in ('phase_started', 'phase_completed'):
            row = {'phase': phase, 'state': state}
            for key in ('runner', 'architecture', 'parent_phase'):
                item = value.get(key)
                allowed = {'gha', 'server'} if key == 'runner' else {'amd64', 'arm64', 'all'} if key == 'architecture' else PHASES | {'root'}
                if type(item) is str and item in allowed:
                    row[key] = item
            for key in ('attempt', 'duration_ms', 'bytes', 'started_at_epoch_ms', 'finished_at_epoch_ms'):
                item = value.get(key)
                if type(item) is int and 0 <= item < 2**63:
                    row[key] = item
            if type(value.get('success')) is bool:
                row['success'] = value['success']
            (completed if state == 'phase_completed' else started).append(row)
        elif type(value.get('stage')) is str and value['stage'] in STAGES:
            row = {'stage': value['stage']}
            for key in ('exit_code', 'remote_stage', 'remote_code'):
                if type(value.get(key)) is int and -128 <= value[key] <= 255:
                    row[key] = value[key]
            if type(phase) is str and phase in PHASES | OPERATIONS:
                row['phase'] = phase
            failures.append(row)
        elif value.get('kind') == 'original_plan_failure_site':
            row = {'kind': 'original_plan_failure_site'}
            if type(value.get('exception_type')) is str and value['exception_type'] in ERRORS:
                row['exception_type'] = value['exception_type']
            if type(value.get('http_status')) is int and 100 <= value['http_status'] <= 599:
                row['http_status'] = value['http_status']
            rows = value.get('source_functions')
            if type(rows) is list:
                row['source_functions'] = [{'function': item['function'], 'line': item['line']} for item in rows[:8]
                    if type(item) is dict and type(item.get('function')) is str and item['function'] in FUNCTIONS
                    and type(item.get('line')) is int and 1 <= item['line'] <= 10000]
            sites.append(row)
    return {'completed_phases': completed[-35:], 'last_started_phase': started[-1] if started else None,
        'failed_phases': [row for row in completed if row.get('success') is False][-8:],
        'failure_records': failures[-8:], 'original_plan_failure_sites': sites[-4:],
        'phase_event_count': len(started) + len(completed)}


def emit(value):
    text = json.dumps(value, sort_keys=True, separators=(',', ':'))
    require(len(text.encode()) <= 60000, 'safe_output_size')
    print(text, flush=True)
    # Public check annotation contains only the strict safe projection. No artifact.
    escaped = text.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
    print('::notice title=C fixed relay safe result::' + escaped, flush=True)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as stream:
            stream.write('Fixed failed relay log projection\n\n```json\n' + text + '\n```\n')


def main():
    token = None
    try:
        require(os.environ.get('GITHUB_REPOSITORY') == REPOSITORY and os.environ.get('GITHUB_EVENT_NAME') == 'push'
            and os.environ.get('GITHUB_REF') == BRANCH, 'reader_context')
        token = os.environ.pop('LOG_READER_GITHUB_TOKEN', None)
        require(type(token) is str and bool(token), 'job_token_missing')
        authenticated = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        anonymous = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        run = api_json('/actions/runs/' + str(RUN) + '/attempts/' + str(ATTEMPT), token, authenticated)
        job = api_json('/actions/jobs/' + str(JOB), token, authenticated)
        verify_identity(run, job)
        text = read_log(token, authenticated, anonymous)
        result = dict(kind='fixed_relay_log_projection', schema_version=1, target_run_id=RUN,
            target_attempt=ATTEMPT, target_job_id=JOB, target_source=SOURCE, identity_verified=True,
            target_job_conclusion='failure', raw_log_saved_or_uploaded=False, **projection(text))
        emit(result)
        return 0
    except ReaderFailure as error:
        value = {'kind': 'fixed_relay_log_reader_failure', 'stage': error.stage}
        if error.status is not None:
            value['http_status'] = error.status
        emit(value)
        return 2
    except BaseException as error:
        name = type(error).__name__
        emit({'kind': 'fixed_relay_log_reader_failure', 'stage': 'internal',
            'exception_type': name if name in ('ValueError', 'JSONDecodeError', 'URLError', 'TimeoutError', 'OSError') else 'other'})
        return 2
    finally:
        token = None


if __name__ == '__main__':
    raise SystemExit(main())
