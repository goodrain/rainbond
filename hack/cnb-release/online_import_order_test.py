"""Both release helpers coexist without replacing a caller's cached module."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
PROBE = r'''
import copy, hashlib, importlib, importlib.util, json, sys
from pathlib import Path
root = Path(sys.argv[1]); order = sys.argv[2]
cnb_dir = root / 'hack/cnb-release'; public_dir = root / 'hack/release'
sys.path[:0] = [str(cnb_dir), str(public_dir)]
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module
if order == 'publication-first':
    sys.path.insert(0, str(public_dir))
    cached = importlib.import_module('release')
    assert Path(cached.__file__).resolve() == public_dir / 'release.py'
else:
    assert 'release' not in sys.modules
    cached = None
cnb = load('_test_cnb_fixture_release', cnb_dir / 'release.py')
import buildkit_proof, online
lock = {'schema_version': 1, 'release': 'v6.13.0-release', 'registry': 'docker.io/example',
        'public_base': 'https://example.invalid/cnb', 'sources': {'builder': {'commit': 'b' * 40}},
        'preparer_sha256': cnb.preparer_hashes(), 'worker_sha256': buildkit_proof.source_hashes(root)}
lock['snapshot'] = cnb.snapshot_id(lock)
lock_hash = hashlib.sha256(cnb.canonical(lock)).hexdigest()
roles = {'builder': 'ubuntu-noble-builder', 'run': 'ubuntu-noble-run', 'php_builder': 'builder-jammy-full',
         'php_run': 'run-jammy-full', 'buildkit': 'buildkit'}
manifest = {'release': lock['release'], 'snapshot': lock['snapshot'], 'lock_sha256': lock_hash,
            'sources': lock['sources'], 'worker_sha256': lock['worker_sha256'],
            'dependency_mirror': lock['public_base'] + '/releases/' + lock['snapshot'] + '/dependencies',
            'images': {role: lock['registry'] + '/' + name + ':6.13.0-cnb.' + lock['snapshot'] + '.100.1@sha256:' + 'a' * 64
                       for role, name in roles.items()},
            'image_architectures': {role: ['amd64'] if role.startswith('php_') else ['amd64', 'arm64'] for role in roles}}
def audit(event, args):
    if event in ('socket.connect', 'socket.bind', 'subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn'):
        raise AssertionError('unexpected external execution')
sys.addaudithook(audit)
first = online.candidate_inputs(manifest, lock, lock_hash)
assert first['build_id'] == '100.1'
if cached is None:
    assert 'release' not in sys.modules, 'candidate import polluted the global release name'
    sys.path.insert(0, str(public_dir))
    cached = importlib.import_module('release')
    assert Path(cached.__file__).resolve() == public_dir / 'release.py'
assert sys.modules['release'] is cached
assert cached.chart_version('v6.13.0-release') == '6.13.0'
assert online.candidate_inputs(manifest, lock, lock_hash) == first
assert sys.modules['release'] is cached
changed = copy.deepcopy(lock); changed['snapshot'] = '0' * 16
try:
    online.candidate_inputs(manifest, changed, lock_hash)
except ValueError:
    pass
else:
    raise AssertionError('invalid snapshot was accepted')
assert sys.modules['release'] is cached
print(json.dumps({'order': order, 'global_module_unchanged': True, 'strict_candidate_gate': True}))
'''


# capability_id: rainbond.release.cnb-online-import-isolation
class OnlineImportOrderTests(unittest.TestCase):
    def check_order(self, order):
        result = subprocess.run([sys.executable, '-B', '-c', PROBE, str(ROOT), order],
                                cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            'order': order, 'global_module_unchanged': True, 'strict_candidate_gate': True})

    def test_publication_first_keeps_the_original_publication_module(self):
        self.check_order('publication-first')

    def test_candidate_first_does_not_poison_later_publication_import(self):
        self.check_order('candidate-first')
