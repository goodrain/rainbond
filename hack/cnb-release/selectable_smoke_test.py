"""Every published UI choice must have a native scanned-runtime acceptance case."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import hashlib
import release
import smoke
import os

import selectable_smoke as matrix


# capability_id: rainbond.release.all-selectable-runtime-smoke
class SelectableSmokeTests(unittest.TestCase):
    def manifest(self):
        versions = {'java': ['8', '17'], 'nodejs': ['22.23.5', '24.23.0'],
                    'python': ['3.10', '3.14'], 'golang': ['1.26', '1.27'],
                    'dotnet': ['8.0', '10.0'], 'php': ['8.3', '8.5']}
        sdk = {'java': ('jre', 'paketo-buildpacks/bellsoft-liberica', ['8.0.482', '17.0.19']),
               'nodejs': ('node', 'paketo-buildpacks/node-engine', versions['nodejs']),
               'python': ('python', 'paketo-buildpacks/cpython', ['3.10.21', '3.14.4']),
               'golang': ('go', 'paketo-buildpacks/go-dist', ['1.26.10', '1.27.4']),
               'dotnet': ('dotnet-core-aspnet-runtime', 'paketo-buildpacks/dotnet-core-aspnet-runtime', ['8.0.32', '10.0.3']),
               'php': ('php', 'paketo-buildpacks/php-dist', ['8.3.36', '8.5.2'])}
        artifacts = []
        for language, (ident, provider, values) in sdk.items():
            for version in values:
                artifacts.append({'id': ident, 'version': version, 'buildpack': provider + '@1.0.0',
                    'architectures': ['amd64'] if language == 'php' else ['amd64', 'arm64'],
                    'path': ident + '/' + version, 'sha256': 'a' * 64,
                    'checksum': 'sha256:' + 'a' * 64, 'uri': 'https://example.invalid/' + ident + '/' + version})
        artifacts.append({'id': 'nginx', 'version': '1.29.5', 'buildpack': 'paketo-buildpacks/nginx@1.4.0',
                          'architectures': ['amd64', 'arm64'], 'path': 'nginx/1.29.5',
                          'sha256': 'a' * 64, 'checksum': 'sha256:' + 'a' * 64,
                          'uri': 'https://example.invalid/nginx/1.29.5'})
        return {'languages': {k: [{'version': v, 'default': i == 0} for i, v in enumerate(values)] for k, values in versions.items()},
                'language_architectures': {k: ['amd64'] if k == 'php' else ['amd64', 'arm64'] for k in versions},
                'raw_dependency_versions': {k: list(v[2]) for k, v in sdk.items()}, 'artifacts': artifacts,
                'images': {k: 'registry.example/' + k + '@sha256:' + 'b' * 64 for k in ('builder', 'run', 'php_builder', 'php_run')},
                'image_architectures': {k: ['amd64'] if k == 'php_builder' else ['amd64', 'arm64'] for k in ('builder', 'run', 'php_builder', 'php_run')},
                'dependency_mirror': 'https://example.invalid/dependencies'}

    def test_every_ui_value_and_existing_node_fixture_is_covered_without_input_mutation(self):
        m = self.manifest(); frozen = copy.deepcopy(m)
        for arch, expected in [('amd64', 18), ('arm64', 16)]:
            plan = matrix.matrix(m, arch)
            self.assertEqual(len(plan['cases']), expected)
            self.assertEqual({(r['language'], r['requested_version']) for r in plan['cases']},
                             {(k, v['version']) for k, values in m['languages'].items()
                              if arch in m['language_architectures'][k] for v in values})
            self.assertEqual({r['fixture'] for r in plan['cases'] if r['language'] == 'nodejs'}, {'npm', 'pnpm', 'yarn', 'nginx'})
        self.assertEqual(m, frozen)

    def test_arm_php_is_explicitly_unsupported_never_a_pass_or_a_build(self):
        plan = matrix.matrix(self.manifest(), 'arm64')
        self.assertEqual([r['requested_version'] for r in plan['unsupported']], ['8.3', '8.5'])
        self.assertTrue(all(r['language'] == 'php' and r['status'] == 'unsupported' for r in plan['unsupported']))
        self.assertFalse(any(r['language'] == 'php' for r in plan['cases']))

    def test_missing_sdk_architecture_or_declared_image_capability_cannot_shrink_the_list(self):
        for edit in ('sdk', 'image', 'scope'):
            m = self.manifest()
            if edit == 'sdk': m['artifacts'] = [r for r in m['artifacts'] if r['version'] != '3.10.21']
            elif edit == 'image': m['image_architectures']['builder'] = ['amd64']
            else: m['language_architectures']['python'] = []
            with self.subTest(edit=edit), self.assertRaises(ValueError): matrix.matrix(m, 'arm64')

    def test_sdk_resolution_uses_highest_exact_series_and_current_architecture(self):
        m = self.manifest(); row = copy.deepcopy(next(r for r in m['artifacts'] if r['version'] == '3.10.21'))
        row.update(version='3.10.22', path='python/3.10.22'); m['artifacts'].append(row);m['raw_dependency_versions']['python'].append('3.10.22')
        case = next(r for r in matrix.matrix(m, 'amd64')['cases'] if r['language'] == 'python' and r['requested_version'] == '3.10')
        self.assertEqual(case['sdk_version'], '3.10.22')
        self.assertEqual(matrix.validate_runtime(case, {'version': '3.10.22', 'architecture': 'x86_64'}, 'amd64')['version'], '3.10.22')
        for wrong in ('3.10.21', '3.14.4'):
            with self.assertRaises(ValueError): matrix.validate_runtime(case, {'version': wrong, 'architecture': 'x86_64'}, 'amd64')

    def test_architectures_may_have_different_patches_of_the_same_ui_series(self):
        m=self.manifest();amd=next(r for r in m['artifacts']if r['version']=='3.10.21');amd['architectures']=['amd64']
        arm=copy.deepcopy(amd);arm.update(version='3.10.20',architectures=['arm64'],path='python/3.10.20');m['artifacts'].append(arm)
        m['raw_dependency_versions']['python']=[]
        for arch,expected in [('amd64','3.10.21'),('arm64','3.10.20')]:
            case=next(c for c in matrix.matrix(m,arch)['cases']if c['language']=='python'and c['requested_version']=='3.10')
            self.assertEqual(case['sdk_version'],expected)

    def test_java8_and_vendor_runtime_build_are_recorded_without_accepting_another_patch(self):
        cases = matrix.matrix(self.manifest(), 'amd64')['cases']
        java8 = next(c for c in cases if c['language'] == 'java' and c['requested_version'] == '8')
        self.assertEqual(matrix.validate_runtime(java8, {'version': '1.8.0_482-b09', 'architecture': 'amd64'}, 'amd64')['version'], '1.8.0_482-b09')
        java17 = next(c for c in cases if c['language'] == 'java' and c['requested_version'] == '17')
        matrix.validate_runtime(java17, {'version': '17.0.19+10-LTS', 'architecture': 'amd64'}, 'amd64')
        for wrong in ('17.0.18+10', '17.0.19-ea'):
            with self.assertRaises(ValueError): matrix.validate_runtime(java17, {'version': wrong, 'architecture': 'amd64'}, 'amd64')

    def test_each_fixture_keeps_the_real_user_selector_and_records_a_runtime_probe(self):
        m = self.manifest()
        for case in matrix.matrix(m, 'amd64')['cases']:
            files, env = matrix.render(m, case)
            key = matrix.SELECTORS[case['language']]
            expected = case['requested_version'] + ('.*' if case['language'] in ('golang', 'python', 'php') else '')
            self.assertEqual(env[key], expected)
            if case['language'] != 'python': self.assertIn('cnb-smoke-runtime:', ''.join(files.values()))
            else: self.assertEqual(files['app.py'], 'print("cnb-smoke")\n')

    def test_acceptance_pins_scan_execution_http_and_all_evidence_to_the_same_config(self):
        m = self.manifest(); events = []; current = {}; config = 'sha256:' + 'f' * 64
        def execute(args):
            if args[:2] == ['pack', 'build']:
                self.assertIn('--run-image', args); self.assertIn('--platform', args)
                current['image'] = args[2]; events.append('build'); return 'real fixture build log'
            if args[:3] == ['docker', 'image', 'inspect']: return json.dumps([{'Id': config, 'Os': 'linux', 'Architecture': 'amd64'}])
            if args[:2] == ['docker', 'run']:
                self.assertEqual(events[-1], 'scan'); self.assertIn(config, args); self.assertIn('none', args)
                if args[-1] == 'nginx -v 2>&1': return 'nginx version: nginx/1.29.5'
                return 'cnb-smoke\ncnb-smoke-runtime:' + json.dumps(current['runtime'])
            return ''
        def scan(*args):
            case = args[-2]; current['runtime'] = {'version': ('go' if case['language'] == 'golang' else '') + case['sdk_version'], 'architecture': 'amd64'}
            events.append('scan'); self.assertEqual(args[2], config)
        def http(image, arch):
            self.assertEqual(image, config); self.assertEqual(events[-1], 'scan')
            return ('cnb-smoke\ncnb-smoke-runtime:' + json.dumps(current['runtime'])).encode()
        with tempfile.TemporaryDirectory() as d, patch.object(matrix, 'verify_inputs', return_value={}), patch.object(matrix, 'scan_case', side_effect=scan), patch('smoke.verify_http', side_effect=http):
            result = matrix.accept(m, 'amd64', 'scanner', 'lock', Path(d) / 'proof', execute)
        self.assertTrue(result['complete']); self.assertEqual(len(result['cases']), 18)
        self.assertTrue(all(r['config_digest'] == config and r['status'] == 'passed' for r in result['cases']))

    def test_a_scan_failure_never_runs_that_case_or_claims_complete(self):
        m = self.manifest(); executed = []
        def execute(args):
            executed.append(args)
            if args[:3] == ['docker', 'image', 'inspect']: return json.dumps([{'Id': 'sha256:' + 'f' * 64, 'Os': 'linux', 'Architecture': 'arm64'}])
            return ''
        with tempfile.TemporaryDirectory() as d, patch.object(matrix, 'verify_inputs', return_value={}), patch.object(matrix, 'scan_case', side_effect=ValueError('HIGH remains')):
            target = Path(d) / 'proof'
            with self.assertRaises(ValueError): matrix.accept(m, 'arm64', 'scanner', 'lock', target, execute)
            result = json.loads((target / 'result.json').read_bytes())
        self.assertFalse(result['complete']); self.assertEqual(len(result['cases']), 16)
        self.assertTrue(all(r['status'] == 'failed' for r in result['cases']))
        self.assertFalse(any(a[:2] == ['docker', 'run'] for a in executed))

    def test_generated_node_inventory_failure_keeps_the_complete_receipt_false(self):
        m = self.manifest();case = next(c for c in matrix.matrix(m, 'amd64')['cases'] if c['fixture'] == 'npm')
        def execute(args):
            if args[:3] == ['docker', 'image', 'inspect']:return json.dumps([{'Id':'sha256:'+'f'*64,'Os':'linux','Architecture':'amd64'}])
            if args[:2] == ['docker', 'run']:return 'cnb-smoke-runtime:'+json.dumps({'version':case['sdk_version'],'architecture':'x64'})
            return ''
        with tempfile.TemporaryDirectory()as d,patch.object(matrix,'verify_inputs',return_value={'runtime_inputs':{'roles':{}}}),patch.object(matrix,'matrix',return_value={'cases':[case],'unsupported':[]}),patch.object(matrix,'scan_case'),patch('runtime_matrix.accept',side_effect=ValueError('physical inventory changed'))as cold:
            target=Path(d)/'proof'
            with self.assertRaisesRegex(ValueError,'physical inventory'):matrix.accept(m,'amd64','scanner','lock',target,execute)
            result=json.loads((target/'result.json').read_bytes())
        self.assertTrue(result['version_cases_complete']);self.assertFalse(result['complete'])
        self.assertIs(cold.call_args.kwargs['all_versions'],True)

    def test_nondefault_python_uses_fresh_strict_scan_and_existing_offline_runtime_policy(self):
        m=self.manifest();case=next(c for c in matrix.matrix(m,'amd64')['cases']if c['language']=='python'and not c['default'])
        def raw(*args):Path(args[-1]).write_bytes(b'original raw');return 0,b'original raw'
        with tempfile.TemporaryDirectory()as d,patch.object(matrix.upstream,'scan_raw',side_effect=raw),patch.object(matrix.upstream,'raw_findings',return_value=({},[])),patch.object(matrix.upstream,'runtime',return_value={'checks':'existing-policy'})as runtime,patch.object(matrix.upstream,'scan_python')as default:
            matrix.scan_case('scanner','image','sha256:'+'f'*64,'amd64',m,'lock',case,Path(d))
            self.assertEqual((Path(d)/'scan/trivy-raw.json').read_bytes(),b'original raw')
        default.assert_not_called();self.assertEqual(runtime.call_args.args[-1],case['requested_version'])

    def test_lock_snapshot_and_scanner_must_match_before_any_native_case(self):
        m=self.manifest();scanner='docker.io/scanner@sha256:'+'a'*64
        lock={'release':'v6.13.0-release','sources':{},'scanner':scanner,'preparer_sha256':{}}
        lock['snapshot']=release.snapshot_id(lock);raw=json.dumps(lock).encode()
        m.update(release=lock['release'],snapshot=lock['snapshot'],sources={},lock_sha256=hashlib.sha256(raw).hexdigest())
        with tempfile.TemporaryDirectory()as d,patch.object(matrix.upstream,'native'),patch.object(matrix.inventory,'validate_manifest'),patch.object(release,'verify_preparers'),patch.object(release,'verify_noble_repair'):
            p=Path(d).resolve()/'lock.json';p.write_bytes(raw);matrix.verify_inputs(m,'amd64',scanner,p)
            bad=copy.deepcopy(m);bad['snapshot']='changed'
            with self.assertRaisesRegex(ValueError,'immutable source lock'):matrix.verify_inputs(bad,'amd64',scanner,p)

    def test_normal_native_workflow_requires_the_all_versions_mode_and_keeps_logs(self):
        workflow=(Path(matrix.__file__).resolve().parents[2]/'.github/workflows/cnb-smoke.yml').read_text()
        self.assertIn('smoke.py --all-versions --lock',workflow)
        self.assertIn('cnb-scan-evidence/**/*.log',workflow)

    def test_cli_failure_cannot_mark_an_architecture_smoked(self):
        with tempfile.TemporaryDirectory()as d:
            p=Path(d)/'manifest.json';p.write_text(json.dumps(self.manifest()))
            with patch('sys.argv',['smoke.py','--all-versions','--manifest',str(p),'--lock','lock','--architecture','amd64','--scanner','scanner']),patch.object(matrix,'accept',side_effect=ValueError('case failed')):
                with self.assertRaises(ValueError):smoke.main()
            self.assertNotIn('smoke_architectures',json.loads(p.read_bytes()))

    def test_cli_success_records_all_version_evidence_only_after_the_complete_matrix(self):
        m=self.manifest()
        def accept(manifest,arch,scanner,lock,target):
            target.mkdir(parents=True);result={'complete':True,'cases':[{'status':'passed'}]*18,'supported_ui_choices':12,'unsupported':[]}
            (target/'result.json').write_bytes(matrix.canonical(result));return result
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);p=root/'manifest.json';p.write_text(json.dumps(m));before=p.read_bytes()
            with patch.dict(os.environ,{'CNB_SCAN_EVIDENCE_DIR':str(root/'evidence')}),patch('sys.argv',['smoke.py','--all-versions','--manifest',str(p),'--lock','lock','--architecture','amd64','--scanner','scanner']),patch.object(matrix,'accept',side_effect=accept),patch.object(smoke,'select_fixtures')as defaults:
                smoke.main()
            value=json.loads(p.read_bytes());self.assertEqual(value['smoke_architectures'],['amd64']);receipt=value['all_version_smoke']['amd64']
            self.assertEqual(receipt['input_manifest_sha256'],hashlib.sha256(before).hexdigest());self.assertEqual(receipt['cases'],18);defaults.assert_not_called()
            self.assertEqual(receipt['manifest_identity_sha256'],matrix.manifest_identity(m))
            self.assertEqual(value['languages'],m['languages'])

    def test_missing_duplicate_marker_and_wrong_runtime_architecture_are_rejected(self):
        for raw in ('cnb-smoke','cnb-smoke-runtime:{}\ncnb-smoke-runtime:{}'):
            with self.assertRaises(ValueError):matrix.parse_runtime(raw)
        case=matrix.matrix(self.manifest(),'amd64')['cases'][0]
        with self.assertRaises(ValueError):matrix.validate_runtime(case,{'version':case['sdk_version'],'architecture':'arm64'},'amd64')

    def test_merged_receipt_must_cover_the_actual_manifest_choices_and_architecture(self):
        m=self.manifest();plan=matrix.matrix(m,'amd64');receipt={'complete':True,'cases':18,'supported_ui_choices':12,'unsupported':[],
            'manifest_identity_sha256':matrix.manifest_identity(m),
            'plan_sha256':hashlib.sha256(matrix.canonical(plan)).hexdigest(),'input_manifest_sha256':'a'*64,'result_sha256':'b'*64}
        matrix.validate_receipt(m,'amd64',receipt)
        for key,value in [('cases',17),('complete',False),('supported_ui_choices',11),('plan_sha256','c'*64)]:
            with self.subTest(key=key),self.assertRaises(ValueError):matrix.validate_receipt(m,'amd64',{**receipt,key:value})
        with self.assertRaises(ValueError):matrix.validate_receipt(m,'arm64',receipt)

    def identity_receipt(self, manifest):
        plan = matrix.matrix(manifest, 'amd64')
        return {'complete': True, 'cases': len(plan['cases']), 'supported_ui_choices': 12, 'unsupported': [],
                'plan_sha256': hashlib.sha256(matrix.canonical(plan)).hexdigest(),
                'manifest_identity_sha256': hashlib.sha256(matrix.canonical(manifest)).hexdigest(),
                'input_manifest_sha256': 'a' * 64, 'result_sha256': 'b' * 64}

    def test_same_version_plan_receipt_cannot_move_to_another_builder_or_run(self):
        original = self.manifest(); receipt = self.identity_receipt(original)
        matrix.validate_receipt(original, 'amd64', receipt)
        for image in ('builder', 'run', 'php_builder', 'php_run'):
            changed = copy.deepcopy(original)
            changed['images'][image] = 'registry.example/replacement@sha256:' + 'c' * 64
            self.assertEqual(matrix.matrix(changed, 'amd64'), matrix.matrix(original, 'amd64'))
            with self.subTest(image=image), self.assertRaises(ValueError):
                matrix.validate_receipt(changed, 'amd64', receipt)

    def test_native_added_fields_do_not_change_the_candidate_identity(self):
        original = self.manifest(); receipt = self.identity_receipt(original)
        changed = copy.deepcopy(original)
        changed.update(smoke_architectures=['amd64'], buildkit_smoke={'amd64': {'actual': True}},
                       all_version_smoke={'amd64': receipt})
        matrix.validate_receipt(changed, 'amd64', receipt)

    def test_receipt_identity_also_binds_lock_sources_and_remaining_base_fields(self):
        original = self.manifest(); receipt = self.identity_receipt(original)
        for field, value in [('lock_sha256', 'c' * 64), ('sources', {'helper': 'new-source'}),
                             ('dependency_mirror', 'https://example.invalid/new-mirror')]:
            changed = copy.deepcopy(original); changed[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                matrix.validate_receipt(changed, 'amd64', receipt)

    def test_hosted_merge_rejects_a_receipt_from_other_images_even_with_the_same_plan(self):
        import hosted
        from hosted_test import fixture, native_result
        from types import SimpleNamespace
        plan = matrix.matrix(self.manifest(), 'amd64')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); path, original, _ = fixture(root)
            receipt = {'complete': True, 'cases': len(plan['cases']), 'supported_ui_choices': 12,
                       'unsupported': [], 'plan_sha256': hashlib.sha256(matrix.canonical(plan)).hexdigest(),
                       'manifest_identity_sha256': hashlib.sha256(matrix.canonical(original)).hexdigest(),
                       'input_manifest_sha256': 'a' * 64, 'result_sha256': 'b' * 64}
            results = root / 'native'; results.mkdir()
            args = SimpleNamespace(manifest=path, results_dir=results, output=root / 'merged.json')
            with patch.object(matrix, 'matrix', return_value=plan):
                for arch in ('amd64', 'arm64'):
                    value = native_result(original, arch); value['all_version_smoke'] = {arch: receipt}
                    release.write_json(results / (arch + '.json'), value)
                hosted.merge_smoke(args)
                changed = copy.deepcopy(original)
                changed['images']['builder'] = 'registry.example/new-builder@sha256:' + 'c' * 64
                changed['images']['run'] = 'registry.example/new-run@sha256:' + 'd' * 64
                release.write_json(path, changed)
                for arch in ('amd64', 'arm64'):
                    value = native_result(changed, arch); value['all_version_smoke'] = {arch: receipt}
                    release.write_json(results / (arch + '.json'), value)
                with self.assertRaisesRegex(ValueError, 'receipt differs'):
                    hosted.merge_smoke(args)
