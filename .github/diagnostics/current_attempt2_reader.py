"""Read only the fixed 48-second failure; expose public source locations and safe phases."""
import ast
import json
import os
from pathlib import Path
import re
import sys

import fixed_reader_transport as reader

reader.RUN = 47873047527
reader.ATTEMPT = 2
reader.JOB = 146862119463
reader.SOURCE = 'b6c3c591ead5eba733d028204d116c3c2ac23547'
reader.BRANCH = 'refs/heads/codex/cnb-reserve-replay-a-20261208'
ORIGINAL_PROJECTION = reader.projection
ROOT = Path(__file__).resolve().parents[2] / 'hack/cnb-release'
ALLOWED = {}
for path in ROOT.glob('*.py'):
    text = path.read_text()
    tree = ast.parse(text)
    ALLOWED[path.name] = (len(text.splitlines()), {'<module>', *[
        node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]})


def safe_projection(text):
    value = ORIGINAL_PROJECTION(text)
    sites, seen = [], set()
    for match in re.finditer(r'File "([^"\r\n]{1,2048})", line (\d{1,6}), in ([A-Za-z0-9_<>]+)', text):
        name, line, function = Path(match[1]).name, int(match[2]), match[3]
        if name not in ALLOWED:
            continue
        count, names = ALLOWED[name]
        if not 0 < line <= count or function not in names or (name, function, line) in seen:
            continue
        seen.add((name, function, line))
        sites.append({'file': name, 'function': function, 'line': line})
    value['public_source_traceback_sites'] = sites[-12:]
    known_errors = reader.ERRORS | {'RelayFailure', 'Failure', 'CalledProcessError', 'TimeoutExpired', 'EOFError'}
    value['safe_exception_types'] = sorted({name for name in known_errors
        if re.search(r'(?:^|\s)(?:[A-Za-z_]\w*[.])*' + re.escape(name) + ':', text, re.M)})
    return value


def emit(value):
    value['diagnostic_controller_run'] = int(os.environ['GITHUB_RUN_ID'])
    value['diagnostic_controller_source'] = os.environ['GITHUB_SHA']
    value['ready'] = False
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'))
    reader.require(len(raw.encode()) <= 60000, 'safe_output_size')
    Path(os.environ['RUNNER_TEMP'], 'current-attempt2-safe.json').write_text(raw + '\n')
    print('::notice title=A fixed attempt2 safe result::' + raw.replace('%', '%25'), flush=True)


reader.projection = safe_projection
reader.emit = emit

if __name__ == '__main__':
    raise SystemExit(reader.main())
