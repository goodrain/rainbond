#!/usr/bin/env python3
"""Unit tests for the clean single-source-of-truth CNB pipeline and workflow."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
RELEASE_DIR = ROOT / 'hack/release'
for p in (HERE, RELEASE_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import cnb_formal_selector as formal_selector
import pipeline


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


# capability_id: rainbond.release.cnb-clean-pipeline
class CleanCNBPipelineTests(unittest.TestCase):
    def _sample_lock(self):
        lock = {
            'schema_version': 1,
            'release': 'v6.13.0-release',
            'registry': pipeline.DEFAULT_REGISTRY,
            'public_base': pipeline.DEFAULT_PUBLIC_BASE,
            'upstream_builder': {'repository': 'paketo-buildpacks/ubuntu-noble-builder', 'version': '0.0.238'},
            'base': {
                'version': '0.0.167',
                'build': 'docker.io/paketobuildpacks/ubuntu-noble-build:0.0.167@sha256:' + '1' * 64,
                'run': 'docker.io/paketobuildpacks/ubuntu-noble-run:0.0.167@sha256:' + '2' * 64,
            },
            'buildkit': {
                'version': '0.35.2',
                'latest_available': 'v0.35.2',
                'image': 'docker.io/moby/buildkit:v0.35.2@sha256:' + '3' * 64,
            },
            'php': {'mode': 'shared-noble'},
            'sources': {'builder': {'repository': 'goodrain/ubuntu-noble-builder', 'commit': 'a' * 40}},
        }
        lock['snapshot'] = pipeline.snapshot_id(lock)
        return lock

    def _sample_manifest(self, lock, mode='production', run_id='12345'):
        tags = pipeline.compute_target_tags(lock, mode, run_id)
        reg = lock['registry']
        b_digest = 'sha256:' + 'b' * 64
        r_digest = 'sha256:' + '2' * 64
        bk_digest = 'sha256:' + '3' * 64
        builder_ref = f'{reg}/ubuntu-noble-builder:{tags["builder_build_tag"]}@{b_digest}'
        run_ref = f'{reg}/ubuntu-noble-run:{tags["run_tag"]}@{r_digest}'
        bk_ref = f'{reg}/buildkit:{tags["buildkit_tag"]}@{bk_digest}'
        return {
            'schema_version': 1,
            'release': lock['release'],
            'mode': mode,
            'snapshot': lock['snapshot'],
            'lock_sha256': '0' * 64,
            'sources': lock['sources'],
            'images': {
                'builder': builder_ref,
                'run': run_ref,
                'php_builder': builder_ref,
                'php_run': run_ref,
                'buildkit': bk_ref,
            },
            'image_architectures': {
                'builder': ['amd64', 'arm64'],
                'run': ['amd64', 'arm64'],
                'php_builder': ['amd64', 'arm64'],
                'php_run': ['amd64', 'arm64'],
                'buildkit': ['amd64', 'arm64'],
            },
            'image_children': {
                'builder': {'amd64': 'sha256:' + 'c' * 64, 'arm64': 'sha256:' + 'd' * 64},
                'run': {'amd64': 'sha256:' + 'e' * 64, 'arm64': 'sha256:' + 'f' * 64},
            },
            'upstream_versions': {
                'builder': '0.0.238',
                'run': '0.0.167',
                'buildkit': '0.35.2',
            },
            'languages': {
                'java': [{'version': '17', 'default': True}, {'version': '21', 'default': False}],
                'nodejs': [{'version': '24.13.0', 'default': True}],
                'python': [{'version': '3.14', 'default': True}],
                'golang': [{'version': '1.26', 'default': True}],
                'dotnet': [{'version': '10.0', 'default': True}],
                'php': [{'version': '8.3', 'default': True}, {'version': '8.4', 'default': False}],
            },
            'language_architectures': {
                'java': ['amd64', 'arm64'],
                'nodejs': ['amd64', 'arm64'],
                'python': ['amd64', 'arm64'],
                'golang': ['amd64', 'arm64'],
                'dotnet': ['amd64', 'arm64'],
                'php': ['amd64', 'arm64'],
            },
            'nginx_buildpack_version': '1.4.1',
            'dependency_mirror': f'{lock["public_base"]}/releases/{lock["snapshot"]}/dependencies',
            'artifacts': [],
            'buildpacks': [],
            'buildkit': {
                'version': '0.35.2',
                'latest_available': 'v0.35.2',
                'image': bk_ref,
                'upstream_image': lock['buildkit']['image'],
            },
            'packages': [],
            'console_generated_files': {},
        }

    def test_repo_of_preserves_host_port(self):
        self.assertEqual(
            pipeline._repo_of('127.0.0.1:45713/rainbond/ubuntu-noble-builder@sha256:' + 'a' * 64),
            '127.0.0.1:45713/rainbond/ubuntu-noble-builder',
        )
        self.assertEqual(
            pipeline._repo_of('127.0.0.1:45713/rainbond/ubuntu-noble-builder:unlabeled-amd64@sha256:' + 'a' * 64),
            '127.0.0.1:45713/rainbond/ubuntu-noble-builder',
        )
        self.assertEqual(
            pipeline._repo_of('registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:0.0.238@sha256:' + 'b' * 64),
            'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder',
        )

    def test_target_tags_isolate_test_from_production(self):
        lock = self._sample_lock()
        test_tags = pipeline.compute_target_tags(lock, 'test', '99999')
        self.assertEqual(test_tags['run_tag'], 'test-0.0.167-99999')
        self.assertEqual(test_tags['builder_build_tag'], 'test-0.0.238-99999')
        self.assertEqual(test_tags['buildkit_tag'], 'test-0.35.2-99999')
        # None of the test tags may be pure semver tags.
        for val in test_tags.values():
            self.assertIsNone(pipeline.SEMVER_RE.fullmatch(val))

        prod_tags = pipeline.compute_target_tags(lock, 'production', '99999')
        self.assertEqual(prod_tags['run_tag'], '0.0.167')
        self.assertEqual(prod_tags['builder_build_tag'], 'cand-0.0.238-99999')
        self.assertEqual(prod_tags['builder_formal_tag'], '0.0.238')
        self.assertEqual(prod_tags['buildkit_tag'], 'v0.35.2')

    def test_copy_immutable_refuses_conflicting_overwrite(self):
        src = 'docker.io/paketobuildpacks/ubuntu-noble-run:0.0.167@sha256:' + '2' * 64
        dst = 'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-run:0.0.167'
        with mock.patch.object(pipeline, 'remote_digest_or_none', return_value='sha256:' + '9' * 64):
            with self.assertRaisesRegex(ValueError, 'refusing to overwrite'):
                pipeline.copy_immutable(src, dst)

        with mock.patch.object(pipeline, 'remote_digest_or_none', return_value='sha256:' + '2' * 64), \
             mock.patch.object(pipeline, 'pin_image', return_value=dst + '@sha256:' + '2' * 64), \
             mock.patch.object(pipeline, 'run_cmd') as run_mock:
            pinned = pipeline.copy_immutable(src, dst)
            self.assertEqual(pinned, dst + '@sha256:' + '2' * 64)
            run_mock.assert_not_called()

    def test_publish_and_freeze_test_mode_never_touches_formal_or_repo(self):
        lock = self._sample_lock()
        manifest = self._sample_manifest(lock, mode='test', run_id='42')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_p = root / 'lock.json'
            manifest_p = root / 'manifest.json'
            out_dir = root / 'out'
            repo = root / 'repo'
            repo.mkdir()
            lock_p.write_text(json.dumps(lock))
            manifest_p.write_text(json.dumps(manifest))

            with mock.patch.object(pipeline, 'copy_immutable') as copy_mock, \
                 mock.patch.object(pipeline, '_upload_json_to_tos') as upload_mock:
                args = mock.MagicMock(
                    manifest=str(manifest_p),
                    lock=str(lock_p),
                    mode='test',
                    smoke_dir=None,
                    require_smoke=False,
                    repo=str(repo),
                    tos_prefix='tos://buildpack/cnb',
                    tosutil='/usr/bin/true',
                    source_repository='goodrain/rainbond',
                    source_commit='a' * 40,
                    workflow_run_id='42',
                    workflow_run_attempt=1,
                    output_dir=str(out_dir),
                )
                result = pipeline.cmd_publish_and_freeze(args)
                self.assertEqual(result['mode'], 'test')
                copy_mock.assert_not_called()
                upload_mock.assert_not_called()
                self.assertTrue((out_dir / 'publication-test.json').is_file())
                self.assertFalse((repo / 'hack/cnb-release/cnb-release.json').exists())

    def test_publish_and_freeze_production_passes_formal_selector_verify_frozen(self):
        lock = self._sample_lock()
        manifest = self._sample_manifest(lock, mode='production', run_id='88888')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_p = root / 'lock.json'
            manifest_p = root / 'manifest.json'
            smoke_dir = root / 'smokes'
            smoke_dir.mkdir()
            out_dir = root / 'out'
            repo = root / 'repo'
            (repo / 'hack/cnb-release').mkdir(parents=True)
            (repo / 'util/constants').mkdir(parents=True)
            lock_p.write_bytes(pipeline.canonical_bytes(lock))
            manifest_p.write_text(json.dumps(manifest))

            for arch in ('amd64', 'arm64'):
                (smoke_dir / f'smoke-{arch}.json').write_text(json.dumps({
                    'passed': True,
                    'snapshot': lock['snapshot'],
                    'builder': manifest['images']['builder'],
                    'architecture': arch,
                }))

            uploaded = {}

            def fake_copy(src, dst, required_arches=('amd64', 'arm64')):
                digest = src.rsplit('@', 1)[1]
                return f'{dst}@{digest}'

            def fake_upload(tosutil, conf, tos_prefix, public_base, rel_path, raw):
                url = f'{public_base.rstrip("/")}/{rel_path.lstrip("/")}'
                uploaded[rel_path] = raw
                return {'url': url, 'destination': tos_prefix + '/' + rel_path, 'sha256': _sha(raw), 'size': len(raw)}

            def fake_make_conf(folder):
                p = folder / 'tos.config'
                p.write_text('dummy')
                return p

            with mock.patch.object(pipeline, 'copy_immutable', side_effect=fake_copy), \
                 mock.patch.object(pipeline, '_upload_json_to_tos', side_effect=fake_upload), \
                 mock.patch.object(pipeline, '_try_reuse_existing_publication', return_value=None), \
                 mock.patch.object(pipeline, '_make_tos_config', side_effect=fake_make_conf):
                args = mock.MagicMock(
                    manifest=str(manifest_p),
                    lock=str(lock_p),
                    mode='production',
                    smoke_dir=str(smoke_dir),
                    require_smoke=True,
                    repo=str(repo),
                    tos_prefix='tos://buildpack/cnb',
                    tosutil='/usr/bin/true',
                    source_repository='goodrain/rainbond',
                    source_commit='1' * 40,
                    workflow_run_id='88888',
                    workflow_run_attempt=1,
                    output_dir=str(out_dir),
                )
                pub = pipeline.cmd_publish_and_freeze(args)

            # Verify formal Aliyun refs + shared-noble PHP in generated Go constants.
            go_text = (repo / 'util/constants/cnb_release_generated.go').read_text()
            self.assertIn('registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder:0.0.238@sha256:', go_text)
            self.assertIn('registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-run:0.0.167@sha256:', go_text)
            self.assertIn('registry.cn-hangzhou.aliyuncs.com/goodrain/buildkit:v0.35.2@sha256:', go_text)
            go_consts = formal_selector.parse_generated_go_constants(go_text.encode('utf-8'))
            self.assertEqual(go_consts['PHPCNBBuilderImage'], go_consts['CNBBuilderImage'])
            self.assertEqual(go_consts['PHPCNBRunImage'], go_consts['CNBRunImage'])

            # Verify formal publication.json & sdk.json uploaded to exact TOS paths.
            b_hex = pub['builder']['digest'][7:]
            self.assertIn(f'images/sha256/{b_hex}/publication.json', uploaded)
            self.assertIn(f'images/sha256/{b_hex}/sdk.json', uploaded)
            formal_selector.validate_publication(pub)
            formal_selector.validate_sdk_index(uploaded[f'images/sha256/{b_hex}/sdk.json'], pub)

            # Verify frozen repo state passes cnb_formal_selector.verify_frozen!
            verified = formal_selector.verify_frozen(repo, require_clean_git=False)
            self.assertTrue(verified['verified'])
            self.assertTrue(verified['selection_verified'])
            self.assertEqual(verified['builder'], pub['builder']['reference'])
            self.assertEqual(verified['run'], pub['run']['reference'])

    def test_prepare_cnb_release_workflow_is_clean_fast_and_safe(self):
        wf_path = ROOT / '.github/workflows/prepare-cnb-release.yml'
        raw = wf_path.read_text(encoding='utf-8')
        wf = yaml.safe_load(raw)
        inputs = wf[True]['workflow_dispatch']['inputs']
        self.assertEqual(inputs['mode']['default'], 'test')
        self.assertEqual(inputs['mode']['options'], ['test', 'production'])
        self.assertEqual(inputs['run_smoke']['default'], True)

        # Must not contain legacy SSH relay or source-remediation sub-workflows.
        for forbidden in ('sshpass', 'relay.py', 'cnb-buildkit-image.yml', 'cnb-noble-buildpacks.yml', 'cnb-package.yml', 'cnb-smoke.yml'):
            self.assertNotIn(forbidden, raw)

        # Must authenticate both Docker Hub and Aliyun ACR upfront.
        build_text = json.dumps(wf['jobs']['resolve-and-build'])
        self.assertIn('DOCKER_USERNAME', build_text)
        self.assertIn('DOMESTIC_DOCKER_USERNAME', build_text)

        # Retired sub-workflows must be removed.
        for retired in ('cnb-buildkit-image.yml', 'cnb-noble-buildpacks.yml', 'cnb-package.yml', 'cnb-smoke.yml', 'cnb-test-continuation.yml', 'cnb-release-orchestration-acceptance.yml'):
            self.assertFalse((ROOT / '.github/workflows' / retired).exists())

        # Artifact names must not include run_attempt so rerun-failed can download prior jobs' artifacts.
        for job_name, job in wf['jobs'].items():
            for step in job.get('steps', []):
                uses = step.get('uses', '')
                if uses.startswith('actions/upload-artifact@') or uses.startswith('actions/download-artifact@'):
                    name = step.get('with', {}).get('name', '')
                    self.assertNotIn('github.run_attempt', name, f'{job_name} artifact {name} breaks rerun-failed')
                    if uses.startswith('actions/upload-artifact@'):
                        self.assertIs(step.get('with', {}).get('overwrite'), True, f'{job_name} upload {name} needs overwrite')

    def test_run_with_retry_recovers_from_transient_failure(self):
        calls = []
        cleaned = []

        def fake_run(cmd, stream=False, timeout=None):
            calls.append(cmd)
            if len(calls) < 2:
                raise RuntimeError('500 Internal Server Error')
            return 'ok'

        with mock.patch.object(pipeline, 'run_cmd', side_effect=fake_run), \
             mock.patch.object(pipeline.time, 'sleep') as sleep_mock:
            out = pipeline._run_with_retry(
                ['pack', 'build', 'app'],
                label='test-pack',
                attempts=3,
                on_retry=lambda: cleaned.append(True),
            )
        self.assertEqual(out, 'ok')
        self.assertEqual(len(calls), 2)
        self.assertEqual(cleaned, [True])
        sleep_mock.assert_called_once_with(10)

    def test_download_verified_falls_back_to_maven_mirror_on_429(self):
        import io
        import urllib.error

        payload = b'spring-cloud-bindings-jar-bytes'
        sha = _sha(payload)
        seen = []

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def fake_open(req, timeout):
            seen.append(req.full_url)
            if 'repo1.maven.org' in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 429, 'Too Many Requests', {'Retry-After': '5'}, None)
            return _FakeResp(payload)

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / 'artifact.jar'
            with mock.patch.object(pipeline.inventory, '_safe_open', side_effect=fake_open), \
                 mock.patch.object(pipeline.time, 'sleep'):
                got = pipeline._download_verified(
                    'https://repo1.maven.org/maven2/org/springframework/cloud/spring-cloud-bindings/2.1.0/spring-cloud-bindings-2.1.0.jar',
                    f'sha256:{sha}',
                    sha,
                    dest,
                )
            self.assertEqual(got, sha)
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(len(seen), 2)
            self.assertTrue(seen[1].startswith('https://maven.aliyun.com/repository/central/'))

    def test_try_reuse_existing_publication_accepts_same_content_new_run_id(self):
        import io

        lock = self._sample_lock()
        manifest = self._sample_manifest(lock, mode='production', run_id='88888')
        reg = lock['registry']
        b_digest = 'sha256:' + 'b' * 64
        r_digest = 'sha256:' + '2' * 64
        manifest['images']['builder'] = f'{reg}/ubuntu-noble-builder:0.0.238@{b_digest}'
        manifest['images']['run'] = f'{reg}/ubuntu-noble-run:0.0.167@{r_digest}'
        manifest_raw = pipeline.canonical_bytes(manifest)
        _, sdk_raw, _, pub1_raw = pipeline._build_publication_objects(
            manifest, manifest_raw,
            source_repository='goodrain/rainbond', source_commit='1' * 40,
            workflow_run_id='1001', workflow_run_attempt=1,
        )
        _, _, pub2, _ = pipeline._build_publication_objects(
            manifest, manifest_raw,
            source_repository='goodrain/rainbond', source_commit='2' * 40,
            workflow_run_id='1002', workflow_run_attempt=1,
        )

        class _FakeResp(io.BytesIO):
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): self.close()

        with mock.patch.object(pipeline.urllib.request, 'urlopen', return_value=_FakeResp(pub1_raw)):
            reused = pipeline._try_reuse_existing_publication(
                'https://buildpack.rainbond.com/cnb/images/sha256/' + 'b' * 64 + '/publication.json',
                pub2, sdk_raw, trusted_source_repo='goodrain/rainbond',
            )
        self.assertIsNotNone(reused)
        self.assertEqual(reused[0]['evidence']['workflow_run_id'], '1001')
        self.assertEqual(reused[1], pub1_raw)

    def test_apply_policy_defaults_auto_upgrades_when_preferred_or_eligible_eol(self):
        policy = {
            'defaults': {'golang': '1.26', 'dotnet': '10.0', 'nodejs': '24'},
            'default_eligibility': {'dotnet': ['10.0']},
        }
        # Simulate future upstream where Go 1.26 and .NET 10.0 reached EOL, while Node 24 still exists.
        languages = {
            'golang': [{'version': '1.27', 'default': True}, {'version': '1.28', 'default': False}],
            'dotnet': [{'version': '12.0', 'default': True}, {'version': '13.0', 'default': False}],
            'nodejs': [{'version': '24.25.0', 'default': False}, {'version': '26.1.0', 'default': True}],
        }
        out = pipeline._apply_policy_defaults(languages, policy)
        self.assertEqual(next(r['version'] for r in out['golang'] if r['default']), '1.27')
        self.assertEqual(next(r['version'] for r in out['dotnet'] if r['default']), '12.0')
        self.assertEqual(next(r['version'] for r in out['nodejs'] if r['default']), '24.25.0')

    def test_policy_json_follows_upstream_buildpack_defaults_without_manual_pins(self):
        policy = json.loads((HERE / 'policy.json').read_text(encoding='utf-8'))
        self.assertEqual(policy.get('defaults', {}), {})
        self.assertEqual(policy.get('default_eligibility', {}), {})
        languages = {
            'java': [{'version': '17', 'default': False}, {'version': '21', 'default': True}, {'version': '25', 'default': False}],
            'nodejs': [{'version': '24.23.0', 'default': False}, {'version': '26.1.0', 'default': True}],
            'php': [{'version': '8.3', 'default': False}, {'version': '8.4', 'default': False}],
        }
        out = pipeline._apply_policy_defaults(languages, policy)
        self.assertEqual(next(r['version'] for r in out['java'] if r['default']), '21')
        self.assertEqual(next(r['version'] for r in out['nodejs'] if r['default']), '26.1.0')
        self.assertEqual(next(r['version'] for r in out['php'] if r['default']), '8.4')


if __name__ == '__main__':
    unittest.main()
