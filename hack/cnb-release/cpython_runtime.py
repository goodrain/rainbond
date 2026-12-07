"""Exact two-source CPython runtime repair contract; no arbitrary upstream patches."""
import hashlib
import json
from pathlib import Path
import urllib.request

SOURCE_URL = 'https://github.com/paketo-buildpacks/cpython'
SOURCES = {'922d6537afdd2af721c7160bab96628e92cffad4': '1.19.1', '4e862e8a5350d03d8e9e6c0de77888453160b525': '1.19.2'}
HELPERS = {'runtime_pip.go', 'runtime_pip_test.go', 'runtime_pip.whl', 'runtime_sbom.go', 'runtime_sbom_test.go', 'runtime_cache_test.go'}
HOOKS = {'build.go', 'build_test.go', 'run/main.go'}
WHEEL_SHA256 = 'f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13'
WHEEL_URI = 'https://files.pythonhosted.org/packages/07/25/ee8c38ae72d66b844ce8eb9711ba905dba21ca1a8a0c960057c41cd23337/pip-26.3-py3-none-any.whl'
WHEEL_BYTES = 1950951


def file_sha(path):
    path = Path(path)
    if any(p.is_symlink() for p in (path.absolute(), *path.absolute().parents)) or not path.is_file():
        raise ValueError('runtime repair requires its original regular source assets')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def contract(targets, recipe):
    selected = [t for t in targets if t.get('source_url') == SOURCE_URL]
    if not selected:
        return None
    first = selected[0]
    commit = first.get('source_commit')
    if len(selected) != len(targets) or commit not in SOURCES or any(t.get('source_commit') != commit or t.get('buildpack_id') != 'paketo-buildpacks/cpython' or t.get('buildpack_version') != SOURCES[commit] or t.get('build_target') != './run' for t in targets):
        raise ValueError('runtime repair is limited to the two exact CPython source targets')
    runtime = recipe.get('runtime_pip_repair', {})
    records = runtime.get('sources', {})
    item = records.get(commit)
    if (runtime.get('schema_version') != 1 or runtime.get('pip_version') != '26.3' or runtime.get('pip_wheel_sha256') != WHEEL_SHA256
            or runtime.get('pip_wheel') != {'uri': WHEEL_URI, 'sha256': WHEEL_SHA256, 'bytes': WHEEL_BYTES}
            or set(runtime.get('helper_files_sha256', {})) != HELPERS or runtime['helper_files_sha256']['runtime_pip.whl'] != WHEEL_SHA256
            or set(records) != set(SOURCES) or not isinstance(item, dict)
            or item.get('source_url') != SOURCE_URL or item.get('source_commit') != commit
            or item.get('source_tag') != 'v' + SOURCES[commit] or item.get('buildpack_version') != SOURCES[commit]
            or item.get('patch_file') != 'cpython-' + SOURCES[commit] + '-hook.patch'
            or set(item.get('before_files_sha256', {})) != HOOKS or set(item.get('after_files_sha256', {})) != HOOKS
            or set(item.get('expected_module_files_sha256', {})) != {'go.mod', 'go.sum', 'modules.json'}):
        raise ValueError('explicit reviewed runtime patch/helper/module contract is incomplete')
    return item


def stage(targets, recipe, source, output, assets, checked, environment):
    item = contract(targets, recipe)
    if item is None:
        return None
    for name, expected in item['before_files_sha256'].items():
        if file_sha(source / name) != expected:
            raise ValueError('original CPython source hook bytes differ')
    patch = assets / item['patch_file']
    if file_sha(patch) != item['patch_sha256']:
        raise ValueError('explicit CPython hook patch differs')
    helpers = recipe['runtime_pip_repair']['helper_files_sha256']
    contents = {}
    for name, expected in helpers.items():
        if (source / name).exists() or (source / name).is_symlink():
            raise ValueError('runtime helper is already present upstream')
        if name == 'runtime_pip.whl':
            with urllib.request.urlopen(WHEEL_URI, timeout=60) as response:
                body = response.read(WHEEL_BYTES + 1)
            if len(body) != WHEEL_BYTES:
                raise ValueError('fixed official pip wheel byte count differs')
        else:
            asset = assets / (name + '.txt')
            if file_sha(asset) != expected:
                raise ValueError('explicit runtime helper data changed')
            body = asset.read_bytes()
        if hashlib.sha256(body).hexdigest() != expected:
            raise ValueError('runtime helper or fixed official wheel SHA256 differs')
        contents[name] = body
    checked(['git', '-C', source, 'apply', '--check', patch], environment=environment)
    checked(['git', '-C', source, 'apply', patch], environment=environment)
    for name, body in contents.items():
        (source / name).write_bytes(body)
    validate_changes(targets, recipe, source, HOOKS, HELPERS)
    (output / 'runtime-hook.patch').write_bytes(patch.read_bytes())
    return item


def validate_changes(targets, recipe, source, changed, untracked):
    item = contract(targets, recipe)
    if item is None:
        return False
    if set(changed) - (HOOKS | {'go.mod', 'go.sum'}) or set(untracked) != HELPERS:
        raise ValueError('runtime source execution changed files outside the exact reviewed patch/helper set')
    for name, expected in item['after_files_sha256'].items():
        if file_sha(source / name) != expected:
            raise ValueError('CPython runtime hook changed during source execution')
    for name, expected in recipe['runtime_pip_repair']['helper_files_sha256'].items():
        if file_sha(source / name) != expected:
            raise ValueError('CPython runtime helper changed during source execution')
    return True


def module_stream(text):
    decoder = json.JSONDecoder()
    position, rows = 0, {}
    while position < len(text):
        while position < len(text) and text[position].isspace(): position += 1
        if position == len(text): break
        row, position = decoder.raw_decode(text, position)
        if not isinstance(row, dict) or not isinstance(row.get('Path'), str) or row['Path'] in rows:
            raise ValueError('complete unique selected module graph required')
        rows[row['Path']] = row
    if not rows:
        raise ValueError('complete selected module graph is empty')
    return rows


def verify_module_files(item, output):
    for name, expected in item['expected_module_files_sha256'].items():
        if file_sha(output / name) != expected:
            raise ValueError('CPython selected module graph differs from the same actually tested AMD/ARM graph: ' + name)


def verify_linked_modules(info, modules_text, ar):
    graph = module_stream(modules_text)
    allowed_replacement = {'Path': ar['path'], 'Version': ar['version'], 'Sum': ar['sum']}
    for path, selected in graph.items():
        if selected.get('Replace') and (path != ar['replace'] or any(selected['Replace'].get(k) != v for k, v in allowed_replacement.items())):
            raise ValueError('unreviewed module graph replacement')
    seen, replacement_seen, previous, main = set(), set(), None, 0
    for line in info.splitlines()[1:]:
        fields = line.strip().split('\t')
        if fields[0] == 'mod':
            if len(fields) < 3 or fields[1] != 'github.com/paketo-buildpacks/cpython':
                raise ValueError('CPython executable main module changed')
            main += 1
        if fields[0] == 'dep':
            if len(fields) not in (3, 4) or fields[1] in seen or fields[1] not in graph:
                raise ValueError('binary links an unknown or duplicate module')
            selected = graph[fields[1]]
            actual = {'Version': fields[2], 'Sum': fields[3] if len(fields) == 4 else ''}
            expected = {'Version': selected.get('Version', ''), 'Sum': selected.get('Sum', '')}
            if actual != expected:
                raise ValueError('linked module version or h1 differs from the exact selected graph')
            previous = fields[1]
            seen.add(previous)
        if fields[0] == '=>':
            if previous != ar['replace'] or len(fields) != 4 or graph[previous].get('Replace') is None or dict(zip(('Path', 'Version', 'Sum'), fields[1:])) != allowed_replacement:
                raise ValueError('binary replacement differs from the exact audited ar fork')
            replacement_seen.add(previous)
            previous = None
    if main != 1 or ar['replace'] not in seen or replacement_seen != {ar['replace']}:
        raise ValueError('binary must preserve its CPython main module and actual audited ar replacement')
    return True


def verify_flags(item, info, default_godebug):
    settings = {}
    for line in info.splitlines()[1:]:
        fields = line.strip().split('\t')
        if len(fields) == 2 and fields[0] == 'build' and '=' in fields[1]:
            key, value = fields[1].split('=', 1)
            if key in settings:
                raise ValueError('duplicate native build setting')
            settings[key] = value
    compared = {k: v for k, v in settings.items() if k not in ('vcs.modified', 'DefaultGODEBUG')}
    if compared != item['original_build_settings'] or settings.get('DefaultGODEBUG', '') != default_godebug:
        raise ValueError('CPython native flags differ from the original audited binary contract')


def verify_target(item, info, default_godebug, recipe, modules_file):
    item_contract = contract([item], recipe)
    if item_contract is None:
        return False
    output = Path(modules_file).parent
    verify_module_files(item_contract, output)
    verify_linked_modules(info, Path(modules_file).read_text(), recipe['modules']['ar'])
    verify_flags(item, info, default_godebug)
    return True
