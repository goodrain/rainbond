import copy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import shutil
import unittest
from unittest.mock import patch

import cpython_runtime as runtime
import noble_repair as noble

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / 'cpython-runtime'
ORIGINAL_RECIPE_SHA256 = '6765598a432993b6880647d74c92ccfbdd4bc99b3ec54fc4637cbde4d4f830e9'
ORIGINAL_FIXTURE_SHA256 = 'c8620b11f2defd3ce012735a37dd7250f2f9a82d150d9e7b6a94e1b0f2ad6d59'
NATIVE_MODULE_RECEIPTS_SHA256 = '3a26311093c7cfae7f9ba49e71a3716df7be2c3bad9a4e1c05dcd0f92c831d15'


def command(args, environment=None, timeout=30):
    result = subprocess.run([str(a) for a in args], capture_output=True, text=True, env=environment, timeout=timeout)
    if result.returncode:
        raise ValueError('local fixture git failed: ' + result.stderr)
    return result.stdout.strip()


def graph_fixture():
    ar = noble.load_recipe()['modules']['ar']
    rows = [
        {'Path': 'github.com/paketo-buildpacks/cpython', 'Main': True},
        {'Path': 'example.org/original', 'Version': 'v1.2.3', 'Sum': 'h1:original'},
        {'Path': 'example.org/newly-linked-by-physical-syft', 'Version': 'v4.5.6', 'Sum': 'h1:already-selected-version'},
        {'Path': ar['replace'], 'Version': 'v0.0.0-original', 'Replace': {'Path': ar['path'], 'Version': ar['version'], 'Sum': ar['sum']}},
    ]
    graph = '\n'.join(json.dumps(row) for row in rows) + '\n'
    info = ('run: go1.27.5\n\tpath\tgithub.com/paketo-buildpacks/cpython/run\n'
            '\tmod\tgithub.com/paketo-buildpacks/cpython\tv1.19.2+dirty\n'
            '\tdep\texample.org/original\tv1.2.3\th1:original\n'
            '\tdep\texample.org/newly-linked-by-physical-syft\tv4.5.6\th1:already-selected-version\n'
            '\tdep\t' + ar['replace'] + '\tv0.0.0-original\n'
            '\t=>\t' + ar['path'] + '\t' + ar['version'] + '\t' + ar['sum'] + '\n')
    return ar, rows, graph, info


class RuntimeProductionTests(unittest.TestCase):
    def test_only_four_cpython_appearances_change_contract_other_60_targets_and_22_roles_are_exact(self):
        recipe = noble.load_recipe()
        original = copy.deepcopy(recipe)
        original.pop('runtime_pip_repair'); original['recipe_version'] = 'noble-buildpacks-rainbond.1'
        self.assertEqual(hashlib.sha256(noble.canonical(original)).hexdigest(), ORIGINAL_RECIPE_SHA256)
        receipts_bytes = (ASSETS / 'native-module-contracts.json').read_bytes()
        self.assertEqual(hashlib.sha256(receipts_bytes).hexdigest(), NATIVE_MODULE_RECEIPTS_SHA256)
        receipts = json.loads(receipts_bytes)
        self.assertEqual(len(recipe['targets']), 64)
        self.assertEqual(len(recipe['roles']), 22)
        targets = [t for t in recipe['targets'] if t['source_url'] == runtime.SOURCE_URL]
        self.assertEqual(len(targets), 4)
        for target in targets:
            item = runtime.contract([target], recipe)
            self.assertEqual(item['expected_module_files_sha256'], receipts[target['architecture']][target['buildpack_version']])
        helper = recipe['runtime_pip_repair']['helper_files_sha256']
        self.assertEqual(set(helper), runtime.HELPERS)
        for name, expected in helper.items():
            if name == 'runtime_pip.whl':
                self.assertEqual(expected, 'f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13')
                self.assertFalse((ROOT / 'cpython-runtime' / name).exists())
            else:
                self.assertEqual(runtime.file_sha(ROOT / 'cpython-runtime' / (name + '.txt')), expected)

    def test_exact_original_hook_applies_and_all_implementation_unit_cache_and_sbom_bytes_are_preserved(self):
        recipe = noble.load_recipe()
        target = next(t for t in recipe['targets'] if t['source_commit'] == '4e862e8a5350d03d8e9e6c0de77888453160b525')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); source = root / 'source'; source.mkdir(); output = root / 'out'; output.mkdir()
            original_bytes = (ASSETS / 'test-original-files.json').read_bytes()
            self.assertEqual(hashlib.sha256(original_bytes).hexdigest(), ORIGINAL_FIXTURE_SHA256)
            for name, text in json.loads(original_bytes).items():
                file = source / name; file.parent.mkdir(parents=True, exist_ok=True); file.write_bytes(text.encode())
            # Unit fixture exercises download integrity/staging without network;
            # the actual official 513-row wheel is verified by the copied Go tests.
            wheel = b'representative bounded download fixture'
            wheel_sha = hashlib.sha256(wheel).hexdigest()
            recipe = copy.deepcopy(recipe)
            repair = recipe['runtime_pip_repair']
            repair['pip_wheel_sha256'] = wheel_sha
            repair['helper_files_sha256']['runtime_pip.whl'] = wheel_sha
            repair['pip_wheel'] = {'uri': runtime.WHEEL_URI, 'sha256': wheel_sha, 'bytes': len(wheel)}
            with patch.object(runtime, 'WHEEL_SHA256', wheel_sha), patch.object(runtime, 'WHEEL_BYTES', len(wheel)), patch.object(runtime.urllib.request, 'urlopen', return_value=io.BytesIO(wheel)) as download:
                item = runtime.stage([target], recipe, source, output, ASSETS, command, None)
            self.assertEqual(download.call_args.args[0], runtime.WHEEL_URI)
            self.assertEqual(item['source_commit'], target['source_commit'])
            with patch.object(runtime, 'WHEEL_SHA256', wheel_sha), patch.object(runtime, 'WHEEL_BYTES', len(wheel)):
                runtime.validate_changes([target], recipe, source, runtime.HOOKS | {'go.mod', 'go.sum'}, runtime.HELPERS)
            for name, expected in recipe['runtime_pip_repair']['helper_files_sha256'].items():
                self.assertEqual(runtime.file_sha(source / name), expected)
            self.assertIn('runtimePipNeedsRepair', (source / 'build.go').read_text())
            self.assertIn('GenerateRuntimeSBOM', (source / 'run/main.go').read_text())
            (source / 'runtime_pip.go').write_bytes(b'changed source')
            with self.assertRaises(ValueError): runtime.validate_changes([target], recipe, source, runtime.HOOKS, runtime.HELPERS)
            with self.assertRaises(ValueError): runtime.validate_changes([target], recipe, source, runtime.HOOKS | {'unrelated.go'}, runtime.HELPERS)

    def test_bad_download_or_helper_data_fails_before_applying_any_source_patch(self):
        for mutation in ('wheel-sha', 'wheel-size', 'helper-sha'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                root = Path(directory); source = root / 'source'; source.mkdir(); output = root / 'out'; output.mkdir()
                assets = root / 'assets'; shutil.copytree(ASSETS, assets)
                original = json.loads((ASSETS / 'test-original-files.json').read_bytes())
                for name, text in original.items():
                    file = source / name; file.parent.mkdir(parents=True, exist_ok=True); file.write_text(text)
                recipe = copy.deepcopy(noble.load_recipe())
                target = next(t for t in recipe['targets'] if t['source_url'] == runtime.SOURCE_URL)
                wheel = b'representative bounded download fixture'
                wheel_sha = hashlib.sha256(wheel).hexdigest()
                repair = recipe['runtime_pip_repair']
                repair['pip_wheel_sha256'] = wheel_sha
                repair['helper_files_sha256']['runtime_pip.whl'] = wheel_sha
                repair['pip_wheel'] = {'uri': runtime.WHEEL_URI, 'sha256': wheel_sha, 'bytes': len(wheel)}
                payload = wheel
                if mutation == 'wheel-sha': payload = b'X' + wheel[1:]
                elif mutation == 'wheel-size': payload = wheel[:-1]
                else: (assets / 'runtime_pip.go.txt').write_bytes(b'changed implementation')
                with patch.object(runtime, 'WHEEL_SHA256', wheel_sha), patch.object(runtime, 'WHEEL_BYTES', len(wheel)), patch.object(runtime.urllib.request, 'urlopen', return_value=io.BytesIO(payload)), patch('cpython_runtime_test.command') as applied:
                    with self.assertRaises(ValueError): runtime.stage([target], recipe, source, output, assets, applied, None)
                    applied.assert_not_called()
                self.assertEqual((source / 'build.go').read_text(), original['build.go'])
                self.assertFalse((source / 'runtime_pip.go').exists())

    def test_unknown_commit_buildpack_version_target_or_arbitrary_patch_helper_is_rejected(self):
        recipe = noble.load_recipe()
        target = next(t for t in recipe['targets'] if t['source_url'] == runtime.SOURCE_URL)
        for key, value in (('source_commit', '0' * 40), ('buildpack_version', '9.9.9'), ('build_target', './unreviewed'), ('buildpack_id', 'another/id')):
            with self.subTest(key=key), self.assertRaises(ValueError): runtime.contract([{**target, key: value}], recipe)
        for mode in ('patch', 'helper', 'missing-module-graph'):
            changed = copy.deepcopy(recipe)
            item = changed['runtime_pip_repair']['sources'][target['source_commit']]
            if mode == 'patch': item['patch_file'] = '../arbitrary.patch'
            elif mode == 'helper': changed['runtime_pip_repair']['helper_files_sha256']['arbitrary.go'] = '0' * 64
            else: item['expected_module_files_sha256'].pop('modules.json')
            with self.subTest(mode=mode), self.assertRaises(ValueError): runtime.contract([target], changed)

    def test_new_physical_syft_imports_can_link_only_exact_already_selected_module_versions_and_h1(self):
        ar, rows, graph, info = graph_fixture()
        self.assertTrue(runtime.verify_linked_modules(info, graph, ar))
        for wrong in (info.replace('v4.5.6', 'v4.5.7'), info.replace('h1:already-selected-version', 'h1:wrong'),
                      info.replace('example.org/newly-linked-by-physical-syft', 'example.org/unknown-module'),
                      info.replace(ar['sum'], 'h1:wrong-ar'), info.replace(ar['path'], 'example.org/unreviewed-fork')):
            with self.assertRaises(ValueError): runtime.verify_linked_modules(wrong, graph, ar)
        rows[1]['Replace'] = {'Path': 'example.org/unreviewed-fork', 'Version': 'v9', 'Sum': 'h1:arbitrary'}
        with self.assertRaises(ValueError): runtime.verify_linked_modules(info, '\n'.join(json.dumps(row) for row in rows), ar)

    def test_normal_native_source_fetch_registers_the_exact_official_tag_like_actual_native_builds(self):
        class ReachedCheckout(Exception): pass
        recipe = noble.load_recipe()
        for version in ('1.19.1', '1.19.2'):
            target = next(t for t in recipe['targets'] if t['source_url'] == runtime.SOURCE_URL and t['buildpack_version'] == version)
            calls = []
            def execute(argv, **kwargs):
                calls.append(argv)
                if 'checkout' in argv: raise ReachedCheckout()
                return ''
            with tempfile.TemporaryDirectory() as directory, patch.object(noble, 'checked', side_effect=execute), self.assertRaises(ReachedCheckout):
                root = Path(directory)
                noble.compile_source([target], recipe, 'pinned-compiler', root / 'source', root / 'output', root / 'cache', {}, 'amd64')
            fetched = next(argv for argv in calls if 'fetch' in argv)
            self.assertEqual(fetched[-1], 'refs/tags/v' + version + ':refs/tags/v' + version)

    def test_go_mod_sum_and_full_selected_module_json_all_require_native_approved_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = {}
            for name in ('go.mod', 'go.sum', 'modules.json'):
                (root / name).write_bytes(name.encode())
                expected[name] = runtime.file_sha(root / name)
            contract = {'expected_module_files_sha256': expected}
            runtime.verify_module_files(contract, root)
            for name in expected:
                before = (root / name).read_bytes(); (root / name).write_bytes(before + b'changed')
                with self.subTest(name=name), self.assertRaises(ValueError): runtime.verify_module_files(contract, root)
                (root / name).write_bytes(before)

    def test_native_original_flags_and_source_revision_are_not_relaxed(self):
        item = next(t for t in noble.load_recipe()['targets'] if t['source_url'] == runtime.SOURCE_URL)
        info = 'run: go1.27.5\n' + ''.join('\tbuild\t' + k + '=' + v + '\n' for k, v in item['original_build_settings'].items()) + '\tbuild\tvcs.modified=true\n\tbuild\tDefaultGODEBUG=expected\n'
        runtime.verify_flags(item, info, 'expected')
        for wrong in (info.replace('CGO_ENABLED=0', 'CGO_ENABLED=1'), info.replace('vcs.revision=' + item['source_commit'], 'vcs.revision=' + '0' * 40), info.replace('GOARCH=amd64', 'GOARCH=arm64')):
            with self.assertRaises(ValueError): runtime.verify_flags(item, wrong, 'expected')
        with self.assertRaises(ValueError): runtime.verify_flags(item, info, 'different')


if __name__ == '__main__': unittest.main()
