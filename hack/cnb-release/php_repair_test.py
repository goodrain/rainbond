import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import php_repair


ROOT = 'cnb/buildpacks/paketo-buildpacks_yarn/2.6.0'


class PHPRepairTests(unittest.TestCase):
    def test_httpd_repairs_only_the_exact_reported_reachable_module_versions(self):
        recipe = php_repair.load_recipe()
        httpd = php_repair.select_targets(recipe, ['paketo-buildpacks/httpd'])
        modules = php_repair.source_modules(httpd, recipe)
        self.assertEqual({(module['path'], module['version']) for module in modules}, {
            ('github.com/sbomify/ar', 'v0.0.0-20261110120314-cac91ea00b05'),
            ('golang.org/x/net', 'v0.62.0'),
            ('github.com/andybalholm/brotli', 'v1.2.7'),
            ('github.com/klauspost/compress', 'v1.20.2'),
        })
        self.assertTrue(all(module['sum'].startswith('h1:') and module['go_mod_sum'].startswith('h1:') for module in modules))
        for item in recipe['targets']:
            if item['buildpack_id'] != 'paketo-buildpacks/httpd':
                self.assertFalse(any(module['path'] in ('github.com/andybalholm/brotli', 'github.com/klauspost/compress')
                                     for module in php_repair.source_modules([item], recipe)))

    def layer_fixture(self, root):
        original = root / 'old.tar.gz'
        old = b'original-audited-executable'
        with tarfile.open(original, 'w:gz', format=tarfile.PAX_FORMAT) as stream:
            for name, data in [(ROOT + '/buildpack.toml', b'api="0.7"\n[buildpack]\nid="paketo-buildpacks/yarn"\nversion="2.6.0"\n'),
                               (ROOT + '/bin/run', old)]:
                entry = tarfile.TarInfo('/' + name)
                entry.mode = 0o755 if name.endswith('/run') else 0o644
                entry.uid, entry.gid = 1000, 1000
                entry.size = len(data)
                if name.endswith('/run'):
                    entry.pax_headers = {'size': str(len(data)), 'mtime': '1234567890.25'}
                stream.addfile(entry, io.BytesIO(data))
            entry = tarfile.TarInfo('/' + ROOT + '/bin/build')
            entry.type, entry.linkname = tarfile.SYMTYPE, 'run'
            stream.addfile(entry)
        target = {'image_path': '/' + ROOT + '/bin/run', 'sha256': hashlib.sha256(old).hexdigest()}
        new = root / 'new-run'
        new.write_bytes(b'rebuilt-security-fixed-executable-with-a-different-size')
        return original, target, new

    def test_recipe_binds_all_audited_targets_and_marks_upx_as_new_official_source(self):
        recipe = php_repair.load_recipe()
        self.assertEqual(len(recipe['targets']), 37)
        self.assertEqual(len({(item['source_url'], item['source_commit']) for item in recipe['targets']}), 36)
        self.assertEqual(len(recipe['header_applicability']['subjects']), 3)
        self.assertEqual(len(php_repair.select_targets(recipe)), 37)
        upx = php_repair.select_targets(recipe, ['paketo-buildpacks/upx'])[0]
        self.assertEqual(upx['vcs_modified'], 'true')
        self.assertEqual(upx['source_rebuild']['kind'], 'official-source-derivative')
        self.assertEqual(upx['source_rebuild']['original_dirty_patch'], 'unavailable-not-recovered')
        selected = php_repair.select_targets(recipe, ['paketo-buildpacks/yarn'])
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]['buildpack_id'], 'paketo-buildpacks/yarn')
        with self.assertRaises(ValueError):
            php_repair.select_targets(recipe, ['unlocked/provider'])

    def test_unmarked_or_misidentified_dirty_source_is_rejected(self):
        recipe = php_repair.load_recipe()
        for change in ('missing', 'claim-recovery', 'wrong-commit'):
            modified = copy.deepcopy(recipe)
            item = next(item for item in modified['targets'] if item['vcs_modified'] == 'true')
            if change == 'missing':
                item.pop('source_rebuild')
            elif change == 'claim-recovery':
                item['source_rebuild']['original_dirty_patch'] = 'recovered'
            else:
                item['source_rebuild']['source_commit'] = '0' * 40
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'dirty|derivative'):
                php_repair.select_targets(modified)

    def test_upx_module_graph_and_flags_are_exact_and_clean_vcs_is_disclosed(self):
        item = php_repair.select_targets(php_repair.load_recipe(), ['paketo-buildpacks/upx'])[0]
        audit = item['source_rebuild']
        info = 'candidate: go1.27.4\n' + '\n'.join(audit['linked_module_records'] + audit['build_settings'])
        info += '\n\tbuild\tvcs.modified=false\n\tbuild\tDefaultGODEBUG=' + audit['candidate_default_godebug'] + '\n'
        php_repair.verify_upx_buildinfo(item, info, audit['candidate_default_godebug'])
        for wrong in (info.replace('vcs.modified=false', 'vcs.modified=true'),
                      info.replace('CGO_ENABLED=0', 'CGO_ENABLED=1'),
                      info.replace(audit['linked_module_records'][0], ''),
                      info + '\n\tdep\tunreviewed/module\tv1.0.0\th1:extra',
                      info.replace('DefaultGODEBUG=', 'unknown-setting='),
                      info.replace('tracebacklabels=0', 'tracebacklabels=1')):
            with self.assertRaisesRegex(ValueError, 'UPX'):
                php_repair.verify_upx_buildinfo(item, wrong, audit['candidate_default_godebug'])
        with self.assertRaisesRegex(ValueError, 'UPX'):
            php_repair.verify_upx_buildinfo(item, info, 'unreviewed=1')

    def test_upx_source_script_metadata_and_full_module_sum_changes_are_rejected(self):
        item = php_repair.select_targets(php_repair.load_recipe(), ['paketo-buildpacks/upx'])[0]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            expected = {}
            for path in ('scripts/package.sh', 'scripts/build.sh', 'buildpack.toml', 'go.sum'):
                file = root / path; file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('exact audited fixture ' + path)
                expected[path] = php_repair.file_sha(file)
            audit = item['source_rebuild']
            audit['source_script_sha256'] = {key: expected[key] for key in ('scripts/package.sh', 'scripts/build.sh')}
            audit['source_go_sum_sha256'] = expected['go.sum']
            audit['source_buildpack_sha256'] = expected['buildpack.toml']
            php_repair.verify_upx_source(item, root)
            for path in expected:
                with self.subTest(path=path):
                    file = root / path; old = file.read_bytes(); file.write_bytes(old + b'changed')
                    with self.assertRaisesRegex(ValueError, 'UPX'):
                        php_repair.verify_upx_source(item, root)
                    file.write_bytes(old)

    def test_upx_wrong_runtime_artifact_and_failed_behavior_are_not_accepted(self):
        item = php_repair.select_targets(php_repair.load_recipe(), ['paketo-buildpacks/upx'])[0]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); source = root / 'source'; source.mkdir()
            (source / 'buildpack.toml').write_text('version = "{{.version}}"')
            output = root / 'out'; output.mkdir(); (output / 'run').write_bytes(b'candidate fixture')
            with patch.object(php_repair.urllib.request, 'urlopen', return_value=io.BytesIO(b'wrong artifact')), \
                    patch.object(php_repair, 'checked') as command:
                with self.assertRaisesRegex(ValueError, 'SHA256'):
                    php_repair.upx_smoke(item, source, output, 'compiler', {})
                command.assert_not_called()
            artifact = b'exact SHA locked fixture'
            item['source_rebuild']['runtime_dependency']['sha256'] = hashlib.sha256(artifact).hexdigest()
            with patch.object(php_repair.urllib.request, 'urlopen', return_value=io.BytesIO(artifact)), \
                    patch.object(php_repair, 'checked', side_effect=RuntimeError('real compression failed')):
                with self.assertRaisesRegex(RuntimeError, 'compression failed'):
                    php_repair.upx_smoke(item, source, output, 'compiler', {})
            self.assertFalse((output / 'upx-smoke.log').exists())

    def test_replacement_rebuilds_original_layer_and_preserves_metadata_links_and_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old, target, binary = self.layer_fixture(root)
            output = root / 'repaired.tar.gz'
            result = php_repair.replace_layer(old, [target], {ROOT + '/bin/run': binary}, output)
            self.assertEqual(result['diff_id'], php_repair.digest(gzip.decompress(output.read_bytes())))
            with tarfile.open(old) as before, tarfile.open(output) as after:
                self.assertEqual(before.getnames(), after.getnames())
                self.assertEqual(after.extractfile('/' + ROOT + '/bin/run').read(), binary.read_bytes())
                self.assertEqual(after.extractfile('/' + ROOT + '/buildpack.toml').read(), before.extractfile('/' + ROOT + '/buildpack.toml').read())
                self.assertEqual(after.getmember('/' + ROOT + '/bin/build').linkname, 'run')
                entry = after.getmember('/' + ROOT + '/bin/run')
                self.assertEqual((entry.mode, entry.uid, entry.gid), (0o755, 1000, 1000))
                self.assertEqual(entry.pax_headers['mtime'], '1234567890.25')

    def test_missing_or_wrong_audited_executable_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old, target, binary = self.layer_fixture(root)
            for wrong in ({**target, 'sha256': '0' * 64}, {**target, 'image_path': '/missing/bin/run'}):
                with self.subTest(target=wrong), self.assertRaises(ValueError):
                    php_repair.replace_layer(old, [wrong], {wrong['image_path'].lstrip('/'): binary}, root / 'bad.tar.gz')

    def oci_fixture(self, root):
        layout = root / 'oci'
        (layout / 'blobs/sha256').mkdir(parents=True)
        old, target, binary = self.layer_fixture(root)
        old_data = old.read_bytes()
        old_diff = php_repair.digest(gzip.decompress(old_data))
        old_digest = php_repair.digest(old_data)
        (layout / 'blobs/sha256' / old_digest.split(':')[1]).write_bytes(old_data)
        unchanged = b'unchanged layer placeholder'
        unchanged_digest = php_repair.digest(unchanged)
        (layout / 'blobs/sha256' / unchanged_digest.split(':')[1]).write_bytes(unchanged)
        packs = {'paketo-buildpacks/yarn': {'2.6.0': {'api': '0.7', 'targets': [{'os': 'linux', 'arch': 'amd64'}],
                  'name': 'Paketo Yarn', 'layerDiffID': old_diff}}}
        config = {'os': 'linux', 'architecture': 'amd64', 'rootfs': {'type': 'layers', 'diff_ids': [old_diff, 'sha256:' + 'b' * 64]},
                  'config': {'Env': ['UNCHANGED=yes'], 'Labels': {php_repair.LAYERS_LABEL: json.dumps(packs),
                  'io.buildpacks.builder.metadata': 'unchanged original order and stack'}}}
        config_digest, config_size = php_repair._write_blob(layout, config)
        layers = [{'mediaType': 'application/vnd.docker.image.rootfs.diff.tar.gzip', 'digest': old_digest, 'size': len(old_data)},
                  {'mediaType': 'application/vnd.docker.image.rootfs.diff.tar.gzip', 'digest': unchanged_digest, 'size': len(unchanged)}]
        manifest = {'schemaVersion': 2, 'mediaType': 'application/vnd.docker.distribution.manifest.v2+json',
                    'config': {'mediaType': 'application/vnd.docker.container.image.v1+json', 'digest': config_digest, 'size': config_size}, 'layers': layers}
        checksum, size = php_repair._write_blob(layout, manifest)
        (layout / 'index.json').write_text(json.dumps({'schemaVersion': 2, 'manifests': [{'mediaType': manifest['mediaType'], 'digest': checksum, 'size': size}]}))
        output = root / 'replacement.tar.gz'
        replacement = php_repair.replace_layer(old, [target], {ROOT + '/bin/run': binary}, output)
        return layout, config, manifest, old_diff, {**replacement, 'path': str(output)}

    def test_pack_locator_and_image_diffid_point_to_the_actual_rebuilt_layer_without_overlay(self):
        with tempfile.TemporaryDirectory() as folder:
            layout, old_config, old_manifest, old_diff, replacement = self.oci_fixture(Path(folder))
            php_repair.replace_layout_layers(layout, {old_diff: replacement}, {'complete': False, 'recipe_version': 'fixture'})
            index = json.loads((layout / 'index.json').read_text())
            manifest = json.loads(php_repair._blob(layout, index['manifests'][0]).read_text())
            config = json.loads(php_repair._blob(layout, manifest['config']).read_text())
            self.assertEqual(len(manifest['layers']), len(old_manifest['layers']))
            self.assertEqual(manifest['layers'][1], old_manifest['layers'][1])
            self.assertEqual(manifest['layers'][0]['mediaType'], old_manifest['layers'][0]['mediaType'])
            self.assertEqual(config['rootfs']['diff_ids'], [replacement['diff_id'], old_config['rootfs']['diff_ids'][1]])
            packs = json.loads(config['config']['Labels'][php_repair.LAYERS_LABEL])
            self.assertEqual(packs['paketo-buildpacks/yarn']['2.6.0']['layerDiffID'], replacement['diff_id'])
            for key in ('api', 'targets', 'name'):
                self.assertEqual(packs['paketo-buildpacks/yarn']['2.6.0'][key], json.loads(old_config['config']['Labels'][php_repair.LAYERS_LABEL])['paketo-buildpacks/yarn']['2.6.0'][key])
            self.assertEqual(config['config']['Labels']['io.buildpacks.builder.metadata'], 'unchanged original order and stack')
            self.assertEqual(config['config']['Env'], ['UNCHANGED=yes'])

    def test_false_rebuilt_diffid_cannot_update_the_pack_layer_locator(self):
        with tempfile.TemporaryDirectory() as folder:
            layout, _, _, old_diff, replacement = self.oci_fixture(Path(folder))
            replacement['diff_id'] = 'sha256:' + 'c' * 64
            with self.assertRaisesRegex(ValueError, 'DiffID|diff'):
                php_repair.replace_layout_layers(layout, {old_diff: replacement}, {'complete': False})


if __name__ == '__main__':
    unittest.main()
