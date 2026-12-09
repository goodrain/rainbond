"""Execute pinned official 6.12 functions with network/framework boundaries faked.

The fixture contains verbatim function ranges from the reviewed source-files.json
inventory. Python methods keep their original AST, annotations and decorator;
JavaScript only loses the leading ESM export token for execution in node:vm.
No Django install, sibling checkout, network request or platform is required.
"""
import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import textwrap
from types import SimpleNamespace
from typing import Any, Dict, Optional
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / 'fixtures' / 'legacy-upgrade-612-functions.json'
TAG = 'v6.13.0-release'
UI_COMMIT = 'a8a1aa1b9b462ff918eebcdd2cc57933676e7303'
CONSOLE_COMMIT = '14adf3455f4678cbd5c46974cca73ebe2f50a468'
EXPECTED = {
    'fetchVersionData': ('goodrain/rainbond-ui', UI_COMMIT, 'src/services/api.js',
        '56ae366515cf47a71132683e8a16da23ecbb8a1c2a9a91984ee19342f86bc7b1',
        'c6b092b1d96ca5f43e49e3828197df2ed123368a6c723fb8748d8a24376e42c7', 1848, 1856),
    'updateVersion': ('goodrain/rainbond-ui', UI_COMMIT, 'src/services/api.js',
        '56ae366515cf47a71132683e8a16da23ecbb8a1c2a9a91984ee19342f86bc7b1',
        '6132bc46a2b99f9bc53369444bc90a15a3ff7b4daf25f8047c576890d452bc28', 1859, 1868),
    'UpgradeVersionImagesView.get': ('goodrain/rainbond-console', CONSOLE_COMMIT, 'console/views/upgrade.py',
        '2b876c3416522634fd9809755a3c48f0a007b5058db8e0232668f784693ce6df',
        '81163f3a61cef0d5ed588ede47080108d207350546a452b69b90e1f5dffbbc41', 76, 81),
    'UpgradeView.post': ('goodrain/rainbond-console', CONSOLE_COMMIT, 'console/views/upgrade.py',
        '2b876c3416522634fd9809755a3c48f0a007b5058db8e0232668f784693ce6df',
        '31edbd28d4d087b5dc7c51968a6af429b8b9396d07a8572d9d5fb7c40bb56ba4', 27, 35),
    'RegionInvokeApi.upgrade_region': ('goodrain/rainbond-console', CONSOLE_COMMIT, 'www/apiclient/regionapi.py',
        'c5c9903388af292afd16a8a6444b46780ef730f6031cc88ff3887e463da14a62',
        '16f9c02351ee127186a7f9d4e45f8671ab7f88f6d31bc8ccf98960134c6a94f3', 4145, 4150),
}
NODE_DRIVER = r'''
const vm = require('node:vm');
const fs = require('node:fs');
(async () => {
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const calls = [];
  const handleError = () => {};
  const context = vm.createContext({
    apiconfig: {baseUrl: 'https://console.example.invalid'},
    request: async (url, options) => {
      calls.push({url, method: options.method, data: options.data,
        original_error_handler: options.handleError === handleError});
      return options.method === 'get' ? input.images : {legacy_request_returned: true};
    }
  });
  for (const [name, source] of Object.entries(input.functions)) {
    if (!source.startsWith('export async function ' + name + '(')) throw Error('original function prefix differs');
    vm.runInContext(source.replace(/^export /, ''), context, {timeout: 1000});
  }
  const images = await context.fetchVersionData({version: input.version}, handleError);
  await context.updateVersion({value: images}, handleError);
  process.stdout.write(JSON.stringify({calls, posted: JSON.parse(calls[1].data)}));
})().catch(() => {process.stderr.write('isolated legacy function failed'); process.exitCode = 1;});
'''


class ResponseRecord:
    def __init__(self, data, status=200, safe=None):
        self.data, self.status_code, self.safe = data, status, safe


# capability_id: rainbond.release.legacy-612-feed-forwarding
class LegacyUpgradeFeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads(FIXTURE.read_bytes())
        cls.sources = {row['symbol']: row for row in cls.fixture['functions']}
        spec = importlib.util.spec_from_file_location('_legacy_feed_public_release', HERE / 'release.py')
        cls.release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.release)

    def method(self, symbol, context):
        name, method = symbol.split('.')
        tree = ast.parse(textwrap.dedent(self.sources[symbol]['source']))
        self.assertEqual(len(tree.body), 1)
        self.assertIsInstance(tree.body[0], ast.FunctionDef)
        self.assertEqual(tree.body[0].name, method)
        # Only the original method is compiled in its original class name, so
        # RegionInvokeApi's private accessor retains Python name mangling.
        module = ast.Module(body=[ast.ClassDef(name=name, bases=[], keywords=[],
            body=tree.body, decorator_list=[])], type_ignores=[])
        ast.fix_missing_locations(module)
        exec(compile(module, self.sources[symbol]['path'], 'exec'), context)
        return context[name]()

    def feed(self):
        sources = {name: {'kind': 'git', 'repository': 'https://github.com/goodrain/' + name,
                         'commit': str(index) * 40}
                   for index, name in enumerate(('rainbond', 'rainbond-console', 'rainbond-ui',
                                                'rainbond-operator', 'rainbond-chart'), 1)}
        proof = {'schema_version': 2, 'kind': 'rainbond-normal-release-platform-producer',
                 'test_only': False, 'tag': TAG, 'source_origins': sources,
                 'producer': {'repository': 'goodrain/rainbond', 'run_id': 123, 'attempt': 1,
                              'source_sha': '1' * 40, 'workflow_path': '.github/workflows/release.yml'},
                 'images': {}, 'registry_refs': []}
        for role in ('rbd-api', 'rainbond', 'rbd-chaos', 'rbd-worker', 'rbd-mq',
                     'rbd-init-probe', 'rainbond-ui', 'rainbond-operator'):
            digest = hashlib.sha256(role.encode()).hexdigest()
            primary = 'docker.io/rainbond/' + role + ':' + TAG + '@sha256:' + digest
            owner = 'rainbond-console' if role == 'rainbond' else 'rainbond'
            proof['images'][role] = {'image': primary, 'source_commit': sources[owner]['commit']}
            proof['registry_refs'].append({'role': role, 'reference': primary, 'alias_of': None})
            if role != 'rainbond-ui':
                proof['registry_refs'].append({'role': role, 'reference': primary.replace(
                    'docker.io/rainbond/', 'registry.cn-hangzhou.aliyuncs.com/goodrain/'), 'alias_of': primary})
        return [self.release.upgrade_entry(TAG, '2026-12-10', proof)]

    def chain(self, feed, *, reply=None, version=TAG):
        posts = []
        context = {'__name__': 'reviewed_legacy_upgrade', 'Any': Any, 'Dict': Dict, 'Optional': Optional,
                   'Request': object, 'Response': ResponseRecord, 'JsonResponse': ResponseRecord,
                   'never_cache': lambda method: method, 'json': json, 'fetch_json_data': lambda: feed}
        region = self.method('RegionInvokeApi.upgrade_region', context)
        region._RegionInvokeApi__get_region_access_info = lambda tenant, name: ('https://' + name + '.example.invalid', None)
        region._set_headers = lambda value: None
        region.default_headers = {}
        def post(url, headers, *, region, body):
            posts.append({'url': url, 'region': region, 'body': body})
            return None, reply
        region._post = post
        context.update(region_api=region, region_repo=SimpleNamespace(get_all_regions=lambda: [
            SimpleNamespace(region_name='region-a'), SimpleNamespace(region_name='region-b')]),
            general_message=lambda *args, **kwargs: {'legacy_arguments': args, 'legacy_payload': kwargs})
        selected = self.method('UpgradeVersionImagesView.get', context).get(object(), version)
        ui = subprocess.run(['node', '-e', NODE_DRIVER], input=json.dumps({
            'functions': {name: self.sources[name]['source'] for name in ('fetchVersionData', 'updateVersion')},
            'version': version, 'images': selected.data}), text=True, capture_output=True, timeout=15,
            env={'PATH': os.environ['PATH']})
        self.assertEqual(ui.returncode, 0, ui.stderr)
        actual = json.loads(ui.stdout)
        response = self.method('UpgradeView.post', context).post(SimpleNamespace(data=actual['posted']))
        return actual, posts, response

    def test_fixture_keeps_exact_reviewed_repository_commits_files_and_original_function_bytes(self):
        self.assertEqual(self.fixture['schema_version'], 1)
        self.assertEqual(set(self.sources), set(EXPECTED))
        for symbol, expected in EXPECTED.items():
            row = self.sources[symbol]
            self.assertEqual(tuple(row[key] for key in ('repository', 'commit', 'path', 'file_sha256',
                'function_sha256', 'first_line', 'last_line')), expected)
            self.assertEqual(hashlib.sha256(row['source'].encode()).hexdigest(), row['function_sha256'])
            self.assertEqual(len(row['source'].splitlines()), row['last_line'] - row['first_line'] + 1)

    def test_canonical_feed_selects_four_digest_targets_and_keeps_new_mq_for_full_installation(self):
        self.assertEqual(set(self.release.UPGRADE_COMPONENTS), {'rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-worker'})
        images = self.feed()[0]['images']
        self.assertEqual(set(images), set(self.release.UPGRADE_COMPONENTS))
        self.assertTrue(all('@sha256:' in image for image in images.values()))
        self.assertTrue(any(image.endswith('/rbd-mq') for image in self.release.RELEASE_IMAGES))

    def test_actual_legacy_functions_forward_canonical_four_role_digest_feed_to_both_regions(self):
        feed = self.feed(); images = feed[0]['images']
        ui, posts, response = self.chain(feed, reply={'list': []})
        self.assertEqual(ui['posted'], images)
        self.assertEqual(ui['calls'][0]['url'], 'https://console.example.invalid/console/update/versions/' + TAG + '/images')
        self.assertEqual(ui['calls'][1]['url'], 'https://console.example.invalid/console/update')
        self.assertEqual([call['method'] for call in ui['calls']], ['get', 'post'])
        self.assertTrue(all(call['original_error_handler'] for call in ui['calls']))
        self.assertEqual({post['region'] for post in posts}, {'region-a', 'region-b'})
        for post in posts:
            self.assertEqual(post['url'], 'https://' + post['region'] + '.example.invalid/v2/cluster/rbd-upgrade')
            self.assertEqual(json.loads(post['body']), images)
            self.assertNotIn('rbd-mq', json.loads(post['body']))
        self.assertEqual(response.data['legacy_payload']['bean'], {'region-a': {'list': []}, 'region-b': {'list': []}})

    def test_mq_injection_is_still_forwarded_by_old_clients_so_the_public_feed_must_omit_it(self):
        feed = self.feed(); injected = 'registry.cn-hangzhou.aliyuncs.com/goodrain/rbd-mq:' + TAG + '@sha256:' + 'f' * 64
        feed[0]['images']['rbd-mq'] = injected
        ui, posts, _ = self.chain(feed, reply={'list': []})
        self.assertEqual(ui['posted']['rbd-mq'], injected)
        self.assertTrue(all(json.loads(post['body'])['rbd-mq'] == injected for post in posts))

    def test_missing_images_or_unknown_version_is_not_replaced_with_default_targets(self):
        for feed, version in ((None, TAG), ([], TAG), ([{'version': TAG, 'images': None}], TAG), (self.feed(), 'v0.0.0-release')):
            with self.subTest(feed=feed, version=version):
                ui, posts, _ = self.chain(feed, version=version)
                self.assertEqual(ui['posted'], {})
                self.assertTrue(all(json.loads(post['body']) == {} for post in posts))


    def test_matched_version_missing_images_keeps_the_original_error_without_synthesizing_targets(self):
        with patch.object(subprocess, 'run') as node:
            with self.assertRaises(KeyError):
                self.chain([{'version': TAG}])
        node.assert_not_called()

    def test_unknown_target_and_digest_remain_unvalidated_legacy_input(self):
        images = {'unknown-role': 'registry.example/unchanged:tag@sha256:' + 'e' * 64}
        ui, posts, _ = self.chain([{'version': TAG, 'images': images}])
        self.assertEqual(ui['posted'], images)
        self.assertTrue(all(json.loads(post['body']) == images for post in posts))

    def test_legacy_http_200_does_not_synthesize_new_accepted_or_completed_receipts(self):
        for reply in (None, {}, {'list': ['component failed']}, {'unknown_field': 'opaque'}):
            with self.subTest(reply=reply):
                _, _, response = self.chain(self.feed(), reply=reply)
                self.assertEqual(response.status_code, 200)
                payload = response.data['legacy_payload']
                self.assertEqual(set(payload), {'bean'})
                self.assertEqual(payload['bean'], {'region-a': reply, 'region-b': reply})
                self.assertNotIn('success', payload)
                self.assertNotIn('components', payload)
                self.assertNotIn('status', payload)


if __name__ == '__main__':
    unittest.main()
