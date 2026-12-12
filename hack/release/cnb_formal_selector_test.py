"""Tests for formal CNB qualification, pre-compile freeze, and ROI 3-tuple/binary verification."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import yaml

import cnb_formal_selector as selector


ROOT = Path(__file__).resolve().parents[2]
PUBLIC_BASE = 'https://cdn.example.com/cnb'
BUILDER_REPO = 'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-builder'
RUN_REPO = 'registry.cn-hangzhou.aliyuncs.com/goodrain/ubuntu-noble-run'
SNAPSHOT = '0123456789abcdef'
LOCK_SHA = '1' * 64
MANIFEST_SHA = '2' * 64
SOURCE_COMMIT = '3' * 40
ACTIVE_ROI_SHA = '57d9151e997c87ca861d53c7867badd3939f0028'
ACTIVE_ROI_TREE = 'a0782da22826e9ddb662578fe480e0ed224030d2'
ACTIVE_ROI_DISPATCH_REF = 'roi-reviewed-57d9151e997c'
LEGACY_ROI_SHA = 'fcc4a7030c9707453917e6c6f66609d0448be776'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def make_image_graph(repo, arches, *, labels_by_arch=None, seed='base'):
    objects = {}
    children = []
    child_map = {}
    for arch in arches:
        labels = (labels_by_arch or {}).get(arch, {})
        cfg_bytes = compact({
            'os': 'linux',
            'architecture': arch,
            'config': {'Labels': labels},
            'rootfs': {'type': 'layers', 'diff_ids': []},
        })
        cfg_digest = 'sha256:' + sha(cfg_bytes)
        objects[repo + '@' + cfg_digest] = cfg_bytes
        layer_digest = 'sha256:' + sha((seed + '-' + arch).encode())
        manifest_bytes = compact({
            'schemaVersion': 2,
            'mediaType': 'application/vnd.oci.image.manifest.v1+json',
            'config': {
                'mediaType': 'application/vnd.oci.image.config.v1+json',
                'digest': cfg_digest,
                'size': len(cfg_bytes),
            },
            'layers': [{
                'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip',
                'digest': layer_digest,
                'size': 123,
            }],
        })
        child_digest = 'sha256:' + sha(manifest_bytes)
        objects[repo + '@' + child_digest] = manifest_bytes
        child_map[arch] = child_digest
        children.append({
            'mediaType': 'application/vnd.oci.image.manifest.v1+json',
            'digest': child_digest,
            'size': len(manifest_bytes),
            'platform': {'os': 'linux', 'architecture': arch},
        })
    index_bytes = compact({
        'schemaVersion': 2,
        'mediaType': 'application/vnd.oci.image.index.v1+json',
        'manifests': children,
    })
    root_digest = 'sha256:' + sha(index_bytes)
    objects[repo + '@' + root_digest] = index_bytes
    return root_digest, index_bytes, child_map, objects


def make_capability(arch, *, schema_version=3, snapshot=SNAPSHOT, include_php=True):
    languages = {
        'java': [{'version': '21', 'default': True}],
        'nodejs': [{'version': '24.13.0', 'default': True}],
        'python': [{'version': '3.12', 'default': True}],
        'golang': [{'version': '1.24', 'default': True}],
        'dotnet': [{'version': '8.0', 'default': True}],
    }
    if include_php:
        languages['php'] = [{'version': '8.3', 'default': True}]
    if schema_version == 3:
        return {
            'schema_version': 3,
            'snapshot': snapshot,
            'architecture': arch,
            'languages': languages,
        }
    if schema_version == 1:
        return {
            'schema_version': 1,
            'release': 'v6.13.0-release',
            'snapshot': snapshot,
            'architecture': arch,
            'languages': languages,
        }
    return {
        'schema_version': 2,
        'release': 'v6.13.0-release',
        'snapshot': snapshot,
        'architecture': arch,
        'languages': languages,
        'image_role': 'builder',
        'upstream': {'builder': {}, 'run': {}},
        'paired_run': {'kind': 'image'},
    }


def build_formal_fixture(
    *,
    builder_version='0.0.238',
    run_version='0.0.167',
    extra_tags=(),
    builder_aliases=None,
    schema_version=3,
    standard_run_ref='docker.io/paketobuildpacks/ubuntu-noble-run:latest',
    metadata_style='modern',
    mutate_publication=None,
    mutate_sdk=None,
    publish_receipt=True,
):
    arches = ['amd64', 'arm64']
    run_digest, run_index, run_children, run_objects = make_image_graph(RUN_REPO, arches, seed='run-' + run_version)
    labels_by_arch = {}
    for arch in arches:
        cap = make_capability(arch, schema_version=schema_version)
        if metadata_style == 'legacy':
            meta = {'stack': {'runImage': {'image': standard_run_ref}}}
        else:
            meta = {'images': [{'image': standard_run_ref}]}
        labels_by_arch[arch] = {
            selector.CAPABILITY_LABEL: compact(cap).decode(),
            'io.buildpacks.builder.metadata': compact(meta).decode(),
        }
    builder_digest, builder_index, builder_children, builder_objects = make_image_graph(
        BUILDER_REPO, arches, labels_by_arch=labels_by_arch, seed='builder-' + builder_version
    )

    tags_by_repo = {
        BUILDER_REPO: list(extra_tags) + list(builder_aliases or (builder_version,)),
    }
    digests = {
        RUN_REPO + ':' + run_version: run_digest,
    }
    manifests_by_ref = {
        RUN_REPO + ':' + run_version: run_index,
        RUN_REPO + ':' + run_version + '@' + run_digest: run_index,
    }
    for alias in (builder_aliases or (builder_version,)):
        digests[BUILDER_REPO + ':' + alias] = builder_digest
        manifests_by_ref[BUILDER_REPO + ':' + alias] = builder_index
        manifests_by_ref[BUILDER_REPO + ':' + alias + '@' + builder_digest] = builder_index

    all_objects = {**run_objects, **builder_objects}

    manifest_url = PUBLIC_BASE + '/releases/' + SNAPSHOT + '/manifests/' + MANIFEST_SHA + '/cnb-release.json'
    sdk_doc = {
        'schema_version': 1,
        'kind': selector.SDK_BINDING_KIND,
        'snapshot': SNAPSHOT,
        'builder': {
            'digest': builder_digest,
            'roles': ['builder'],
            'architectures': arches,
        },
        'manifestRef': {
            'url': manifest_url,
            'sha256': MANIFEST_SHA,
            'size': 4096,
        },
    }
    if mutate_sdk:
        mutate_sdk(sdk_doc)
    sdk_bytes = selector.canonical_bytes(sdk_doc)
    sdk_url = PUBLIC_BASE + '/images/sha256/' + builder_digest[7:] + '/sdk.json'

    pub_doc = {
        'schema_version': 1,
        'kind': selector.PUBLICATION_KIND,
        'snapshot': SNAPSHOT,
        'lock_sha256': LOCK_SHA,
        'dependency_mirror': PUBLIC_BASE + '/releases/' + SNAPSHOT + '/dependencies',
        'builder': {
            'version': builder_version,
            'tag': builder_version,
            'repository': BUILDER_REPO,
            'reference': BUILDER_REPO + ':' + builder_version + '@' + builder_digest,
            'digest': builder_digest,
            'architectures': arches,
            'children': builder_children,
        },
        'run': {
            'version': run_version,
            'tag': run_version,
            'repository': RUN_REPO,
            'reference': RUN_REPO + ':' + run_version + '@' + run_digest,
            'digest': run_digest,
            'standard_metadata_ref': standard_run_ref,
            'architectures': arches,
            'children': run_children,
        },
        'sdk_binding': {
            'index_url': sdk_url,
            'index_sha256': sha(sdk_bytes),
            'manifest_url': manifest_url,
            'manifest_sha256': MANIFEST_SHA,
            'manifest_size': 4096,
        },
        'evidence': {
            'source_repository': 'goodrain/rainbond',
            'source_commit': SOURCE_COMMIT,
            'workflow_run_id': '98765',
            'workflow_run_attempt': 1,
            'candidate_manifest_sha256': MANIFEST_SHA,
            'native_verified': True,
            'security_verified': True,
        },
    }
    if mutate_publication:
        mutate_publication(pub_doc)
    pub_bytes = selector.canonical_bytes(pub_doc)
    pub_url = PUBLIC_BASE + '/images/sha256/' + builder_digest[7:] + '/publication.json'

    remote_files = {}
    if publish_receipt:
        remote_files[pub_url] = pub_bytes
        remote_files[sdk_url] = sdk_bytes

    commands = []

    def crane_runner(argv):
        commands.append(list(argv))
        action, target = argv[1], argv[2]
        if action == 'ls':
            if target not in tags_by_repo:
                raise AssertionError('unexpected crane ls on repository: ' + target)
            return ('\n'.join(tags_by_repo[target]) + '\n').encode('utf-8')
        if action == 'digest':
            if '@' in target:
                return (target.split('@', 1)[1] + '\n').encode('utf-8')
            return (digests[target] + '\n').encode('utf-8')
        if action == 'manifest':
            if target in manifests_by_ref:
                return manifests_by_ref[target]
            return all_objects[target]
        if action == 'blob':
            return all_objects[target]
        raise AssertionError('unexpected crane command: ' + repr(argv))

    def fetch(url):
        if url not in remote_files:
            raise selector.PublicationNotFound('404: ' + url)
        return remote_files[url]

    reader = selector.CraneReader(runner=crane_runner)
    return reader, fetch, commands, pub_doc, tags_by_repo, digests, manifests_by_ref, all_objects, remote_files


def make_fake_elf(arch):
    machine = {'amd64': 62, 'arm64': 183}[arch]
    header = bytearray(64)
    header[0:6] = b'\x7fELF\x02\x01'
    header[18:20] = machine.to_bytes(2, 'little')
    return bytes(header) + ('payload-' + arch).encode('utf-8')


class FormalSelectorTests(unittest.TestCase):
    # capability_id: rainbond.release.cnb-formal-selector
    def test_selects_highest_qualified_builder_and_verifies_publication_run_and_sdk_without_run_ls(self):
        for style, schema in (('modern', 3), ('legacy', 3), ('modern', 2), ('modern', 1)):
            with self.subTest(style=style, schema=schema):
                reader, fetch, commands, pub_doc, *_ = build_formal_fixture(
                    builder_version='0.0.238',
                    extra_tags=('latest', 'dev-abc', '0.0.239-rc1', '0.0.238-amd64', '0.0.238-rainbond.1', 'v6.13.0-release'),
                    builder_aliases=('0.0.238', 'v0.0.238'),
                    schema_version=schema,
                    metadata_style=style,
                )
                frozen = selector.select(BUILDER_REPO, PUBLIC_BASE, reader=reader, fetch=fetch)
                self.assertEqual(frozen['kind'], selector.FROZEN_SELECTION_KIND)
                self.assertEqual(frozen['builder']['version'], '0.0.238')
                self.assertEqual(frozen['builder']['capability_schema_version'], schema)
                self.assertEqual(frozen['run']['version'], '0.0.167')
                self.assertEqual(frozen['run']['reference'], pub_doc['run']['reference'])
                self.assertEqual(frozen['roi_inputs'], {
                    'cnb_manifest_sha256': MANIFEST_SHA,
                    'cnb_expected_builder': pub_doc['builder']['reference'],
                    'cnb_expected_run': pub_doc['run']['reference'],
                })
                # Never independently enumerate Run tags.
                ls_targets = [cmd[2] for cmd in commands if cmd[1] == 'ls']
                self.assertEqual(ls_targets, [BUILDER_REPO])

    def test_tag_existence_alone_never_qualifies_and_skips_unqualified_newer_tag(self):
        # Sole tag without publication.json MUST fail.
        reader, fetch, *_ = build_formal_fixture(publish_receipt=False)
        with self.assertRaisesRegex(ValueError, 'no formal CNB Builder version'):
            selector.select(BUILDER_REPO, PUBLIC_BASE, reader=reader, fetch=fetch)

        # Newer tag 0.0.239 has no publication.json (404), older 0.0.238 IS qualified -> selects 0.0.238.
        reader, fetch, _, pub_doc, tags_by_repo, digests, manifests_by_ref, all_objects, _ = build_formal_fixture(
            builder_version='0.0.238',
        )
        newer_labels = {
            arch: {
                selector.CAPABILITY_LABEL: compact(make_capability(arch, schema_version=3)).decode(),
                'io.buildpacks.builder.metadata': compact({'images': [{'image': 'docker.io/paketobuildpacks/ubuntu-noble-run:latest'}]}).decode(),
            }
            for arch in ('amd64', 'arm64')
        }
        newer_digest, newer_index, _, newer_objs = make_image_graph(BUILDER_REPO, ['amd64', 'arm64'], labels_by_arch=newer_labels, seed='builder-0.0.239')
        tags_by_repo[BUILDER_REPO].append('0.0.239')
        digests[BUILDER_REPO + ':0.0.239'] = newer_digest
        manifests_by_ref[BUILDER_REPO + ':0.0.239'] = newer_index
        all_objects.update(newer_objs)
        frozen = selector.select(BUILDER_REPO, PUBLIC_BASE, reader=reader, fetch=fetch)
        self.assertEqual(frozen['builder']['version'], '0.0.238')
        self.assertEqual(frozen['builder']['digest'], pub_doc['builder']['digest'])

    def test_rejects_conflicting_equal_version_aliases_and_invalid_publication_evidence(self):
        # Conflicting equal-version aliases (0.0.238 vs v0.0.238) abort immediately.
        reader, fetch, _, _, _, digests, manifests_by_ref, all_objects, _ = build_formal_fixture(
            builder_aliases=('0.0.238', 'v0.0.238'),
        )
        alt_digest, alt_index, _, alt_objs = make_image_graph(BUILDER_REPO, ['amd64', 'arm64'], seed='conflict')
        digests[BUILDER_REPO + ':v0.0.238'] = alt_digest
        manifests_by_ref[BUILDER_REPO + ':v0.0.238'] = alt_index
        all_objects.update(alt_objs)
        with self.assertRaisesRegex(ValueError, 'conflicting digests'):
            selector.select(BUILDER_REPO, PUBLIC_BASE, reader=reader, fetch=fetch)

        # Tampered publication fields MUST abort (never silently fall back).
        bad_mutations = [
            ('native_false', lambda p: p['evidence'].__setitem__('native_verified', False)),
            ('security_false', lambda p: p['evidence'].__setitem__('security_verified', False)),
            ('untrusted_repo', lambda p: p['evidence'].__setitem__('source_repository', 'evil/rainbond')),
            ('bad_commit', lambda p: p['evidence'].__setitem__('source_commit', 'not-a-sha')),
            ('wrong_kind', lambda p: p.__setitem__('kind', 'other-kind')),
            ('wrong_schema', lambda p: p.__setitem__('schema_version', 2)),
            ('wrong_std_ref', lambda p: p['run'].__setitem__('standard_metadata_ref', 'docker.io/other/run:1.0.0')),
            ('wrong_run_child', lambda p: p['run']['children'].__setitem__('amd64', 'sha256:' + 'f' * 64)),
            ('wrong_builder_child', lambda p: p['builder']['children'].__setitem__('arm64', 'sha256:' + 'e' * 64)),
            ('bad_mirror', lambda p: p.__setitem__('dependency_mirror', PUBLIC_BASE + '/releases/deadbeefdeadbeef/dependencies')),
            ('bad_sdk_sha', lambda p: p['sdk_binding'].__setitem__('index_sha256', '0' * 64)),
        ]
        for name, mutator in bad_mutations:
            with self.subTest(case=name):
                reader, fetch, *_ = build_formal_fixture(mutate_publication=mutator)
                with self.assertRaises(ValueError):
                    selector.select(BUILDER_REPO, PUBLIC_BASE, reader=reader, fetch=fetch)

    def test_verify_frozen_and_roi_inputs_enforce_exact_source_and_clean_tree(self):
        reader, fetch, *_ = build_formal_fixture()
        frozen = selector.select(BUILDER_REPO, PUBLIC_BASE, reader=reader, fetch=fetch)
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder) / 'repo'
            (repo / 'hack/cnb-release').mkdir(parents=True)
            (repo / 'util/constants').mkdir(parents=True)
            lock_raw = b'{"release":"v6.13.0-release","snapshot":"0123456789abcdef"}\n'
            lock_sha = sha(lock_raw)
            frozen['lock_sha256'] = lock_sha

            go_source = (
                'package constants\n\nconst (\n'
                f'\tCNBReleaseLockSHA256 = "{lock_sha}"\n'
                f'\tCNBDependencyMirror = "{frozen["dependency_mirror"]}"\n'
                f'\tCNBBuilderImage = "{frozen["builder"]["reference"]}"\n'
                f'\tCNBRunImage = "{frozen["run"]["reference"]}"\n'
                ')\n'
            ).encode('utf-8')
            (repo / 'util/constants/cnb_release_generated.go').write_bytes(go_source)
            (repo / 'hack/cnb-release/lock.json').write_bytes(lock_raw)
            manifest_doc = {
                'release': 'v6.13.0-release',
                'snapshot': SNAPSHOT,
                'lock_sha256': lock_sha,
                'dependency_mirror': frozen['dependency_mirror'],
                'images': {
                    'builder': frozen['builder']['reference'],
                    'run': frozen['run']['reference'],
                },
                'generated_files': {
                    'util/constants/cnb_release_generated.go': sha(go_source),
                },
                'console_generated_files': {},
            }
            manifest_raw = selector.canonical_bytes(manifest_doc)
            manifest_sha = sha(manifest_raw)
            (repo / 'hack/cnb-release/cnb-release.json').write_bytes(manifest_raw)
            (repo / 'hack/cnb-release/cnb-frozen-selection.json').write_bytes(selector.canonical_bytes(frozen))

            git_env = {
                **os.environ,
                'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
            }
            subprocess.run(['git', 'init', '--quiet'], cwd=repo, env=git_env, check=True)
            subprocess.run(['git', 'add', '.'], cwd=repo, env=git_env, check=True)
            subprocess.run(['git', 'commit', '--quiet', '-m', 'freeze cnb'], cwd=repo, env=git_env, check=True)

            ctx_path = Path(folder) / 'context.json'
            ctx_path.write_bytes(selector.canonical_bytes({
                'online_manifest_sha256': manifest_sha,
                'lock_sha256': lock_sha,
            }))

            verified = selector.verify_frozen(repo, context_path=ctx_path)
            self.assertTrue(verified['verified'])
            self.assertTrue(verified['selection_verified'])
            self.assertEqual(verified['roi_inputs'], {
                'cnb_manifest_sha256': manifest_sha,
                'cnb_expected_builder': frozen['builder']['reference'],
                'cnb_expected_run': frozen['run']['reference'],
            })

            # roi-inputs extracts the exact 3 required bindings.
            extracted = selector.extract_roi_inputs(
                repo / 'hack/cnb-release/cnb-release.json',
                selection_path=repo / 'hack/cnb-release/cnb-frozen-selection.json',
                expected_manifest_sha256=manifest_sha,
                generated_go_path=repo / 'util/constants/cnb_release_generated.go',
            )
            self.assertEqual(extracted, verified['roi_inputs'])

            # Post-E2E dirty overwrite of generated Go file MUST fail.
            (repo / 'util/constants/cnb_release_generated.go').write_bytes(go_source + b'// late edit\n')
            with self.assertRaises(ValueError):
                selector.verify_frozen(repo, context_path=ctx_path)

            # Even if hashes were updated in working tree without a reviewed commit, git cleanliness rejects it.
            updated_go = go_source + b'// uncommitted\n'
            (repo / 'util/constants/cnb_release_generated.go').write_bytes(updated_go)
            manifest_doc['generated_files']['util/constants/cnb_release_generated.go'] = sha(updated_go)
            updated_manifest = selector.canonical_bytes(manifest_doc)
            (repo / 'hack/cnb-release/cnb-release.json').write_bytes(updated_manifest)
            with self.assertRaisesRegex(ValueError, 'uncommitted modifications'):
                selector.verify_frozen(repo, expected_manifest_sha256=sha(updated_manifest))

    # capability_id: rainbond.release.roi-exact-dispatch-and-buildinfo
    def test_dispatch_roi_uses_exact_commit_three_cnb_inputs_and_go_version_m_verification(self):
        builder_ref = BUILDER_REPO + ':0.0.238@sha256:' + 'a' * 64
        run_ref = RUN_REPO + ':0.0.167@sha256:' + 'b' * 64
        urls = {
            'amd64': 'https://get.rainbond.com/roi/roi-amd64',
            'arm64': 'https://get.rainbond.com/roi/roi-arm64',
        }
        binaries = {'amd64': make_fake_elf('amd64'), 'arm64': make_fake_elf('arm64')}

        def make_go_version_m(commit, arch, tag, modified='false'):
            ldflags = f'-X {selector.ROI_VERSION_PKG}.RainbondVersion={tag} -X {selector.ROI_VERSION_PKG}.GitCommit={commit}'
            return (
                f'roi-{arch}: go1.27.4\n'
                f'\tpath\t{selector.ROI_MODULE_PATH}\n'
                f'\tbuild\t-trimpath=true\n'
                f'\tbuild\t-ldflags="{ldflags}"\n'
                f'\tbuild\tCGO_ENABLED=0\n'
                f'\tbuild\tGOOS=linux\n'
                f'\tbuild\tGOARCH={arch}\n'
                f'\tbuild\tvcs=git\n'
                f'\tbuild\tvcs.revision={commit}\n'
                f'\tbuild\tvcs.modified={modified}\n'
            )

        with tempfile.TemporaryDirectory() as folder:
            manifest_path = Path(folder) / 'cnb-release.json'
            manifest_raw = selector.canonical_bytes({
                'release': 'v6.13.0-release',
                'images': {'builder': builder_ref, 'run': run_ref},
            })
            manifest_path.write_bytes(manifest_raw)
            manifest_sha = sha(manifest_raw)

            # Case 1: Published binaries are old commit (even if strings contained TAG), MUST dispatch!
            dispatched_payloads = []
            published_state = {'commit': LEGACY_ROI_SHA}

            def fetch_binary(url):
                return binaries['amd64'] if url.endswith('amd64') else binaries['arm64']

            def buildinfo_runner(argv):
                arch = 'amd64' if argv[-1].endswith('amd64') else 'arm64'
                return make_go_version_m(published_state['commit'], arch, 'v6.13.0-release')

            def api(method, path, body):
                if method == 'GET' and path == 'repos/goodrain/roi/commits/' + ACTIVE_ROI_SHA:
                    return {'sha': ACTIVE_ROI_SHA}
                if method == 'GET' and path == 'repos/goodrain/roi/git/ref/tags/' + ACTIVE_ROI_DISPATCH_REF:
                    return {'ref': 'refs/tags/' + ACTIVE_ROI_DISPATCH_REF, 'object': {'type': 'tag', 'sha': 'a' * 40}}
                if method == 'GET' and path == 'repos/goodrain/roi/commits/' + ACTIVE_ROI_DISPATCH_REF:
                    return {'sha': ACTIVE_ROI_SHA}
                if method == 'GET' and path == 'repos/goodrain/roi/actions/workflows/release-from-rainbond.yml':
                    return {'path': '.github/workflows/release-from-rainbond.yml', 'state': 'active'}
                if method == 'POST' and path == 'repos/goodrain/roi/actions/workflows/release-from-rainbond.yml/dispatches':
                    dispatched_payloads.append(body)
                    return {'workflow_run_id': 7777}
                if method == 'GET' and path == 'repos/goodrain/roi/actions/runs/7777':
                    return {
                        'id': 7777,
                        'head_sha': ACTIVE_ROI_SHA,
                        'event': 'workflow_dispatch',
                        'path': '.github/workflows/release-from-rainbond.yml',
                        'status': 'completed',
                        'conclusion': 'success',
                    }
                raise AssertionError('unexpected API call: ' + method + ' ' + path)

            def watch_run(repo, run_id):
                self.assertEqual((repo, run_id), ('goodrain/roi', 7777))
                published_state['commit'] = ACTIVE_ROI_SHA

            receipt = selector.dispatch_roi_release(
                roi_repo='goodrain/roi',
                roi_workflow='release-from-rainbond.yml',
                roi_sha=ACTIVE_ROI_SHA,
                release_tag='v6.13.0-release',
                manifest_path=manifest_path,
                expected_manifest_sha256=manifest_sha,
                public_urls=urls,
                dispatch_ref=ACTIVE_ROI_DISPATCH_REF,
                api=api,
                watch_run=watch_run,
                fetch_binary=fetch_binary,
                buildinfo_runner=buildinfo_runner,
            )
            self.assertEqual(receipt['status'], 'dispatched')
            self.assertEqual(receipt['dispatch_ref'], ACTIVE_ROI_DISPATCH_REF)
            self.assertEqual(receipt['run_id'], 7777)
            self.assertEqual(len(dispatched_payloads), 1)
            self.assertEqual(dispatched_payloads[0], {
                'ref': ACTIVE_ROI_DISPATCH_REF,
                'inputs': {
                    'tag': 'v6.13.0-release',
                    'cnb_manifest_sha256': manifest_sha,
                    'cnb_expected_builder': builder_ref,
                    'cnb_expected_run': run_ref,
                },
                'return_run_details': True,
            })
            self.assertEqual(receipt['binaries']['amd64']['vcs_revision'], ACTIVE_ROI_SHA)
            self.assertEqual(receipt['binaries']['arm64']['vcs_revision'], ACTIVE_ROI_SHA)

            # Case 2: Re-running now that both published binaries prove exact commit + tag skips cleanly.
            receipt_again = selector.dispatch_roi_release(
                roi_repo='goodrain/roi',
                roi_workflow='release-from-rainbond.yml',
                roi_sha=ACTIVE_ROI_SHA,
                release_tag='v6.13.0-release',
                manifest_path=manifest_path,
                expected_manifest_sha256=manifest_sha,
                public_urls=urls,
                dispatch_ref=ACTIVE_ROI_DISPATCH_REF,
                api=lambda *a: self.fail('should not call GitHub API when both published binaries already match'),
                watch_run=lambda *a: self.fail('should not watch when already published'),
                fetch_binary=fetch_binary,
                buildinfo_runner=buildinfo_runner,
            )
            self.assertEqual(receipt_again['status'], 'already_published')
            self.assertEqual(receipt_again['dispatch_ref'], ACTIVE_ROI_DISPATCH_REF)

            # Case 3: Missing, raw 40-hex SHA, mutable branch, and refs/* --dispatch-ref are strictly rejected.
            published_state['commit'] = LEGACY_ROI_SHA
            with self.assertRaisesRegex(ValueError, '--dispatch-ref is required'):
                selector.dispatch_roi_release(
                    roi_repo='goodrain/roi',
                    roi_workflow='release-from-rainbond.yml',
                    roi_sha=ACTIVE_ROI_SHA,
                    release_tag='v6.13.0-release',
                    manifest_path=manifest_path,
                    expected_manifest_sha256=manifest_sha,
                    public_urls=urls,
                    api=api,
                    watch_run=watch_run,
                    fetch_binary=fetch_binary,
                    buildinfo_runner=buildinfo_runner,
                )
            for bad_ref in (ACTIVE_ROI_SHA, 'main', 'master', 'HEAD', 'refs/heads/main', 'refs/tags/' + ACTIVE_ROI_DISPATCH_REF, 'bad..tag'):
                with self.subTest(bad_ref=bad_ref), self.assertRaisesRegex(ValueError, 'mutable or non-tag ROI dispatch ref'):
                    selector.dispatch_roi_release(
                        roi_repo='goodrain/roi',
                        roi_workflow='release-from-rainbond.yml',
                        roi_sha=ACTIVE_ROI_SHA,
                        release_tag='v6.13.0-release',
                        manifest_path=manifest_path,
                        expected_manifest_sha256=manifest_sha,
                        public_urls=urls,
                        dispatch_ref=bad_ref,
                        api=api,
                        watch_run=watch_run,
                        fetch_binary=fetch_binary,
                        buildinfo_runner=buildinfo_runner,
                    )

            # Case 4: Non-tag ref (missing /git/ref/tags/<ref>) and tag pointing to wrong commit are rejected.
            def api_missing_tag(method, path, body):
                if method == 'GET' and path == 'repos/goodrain/roi/git/ref/tags/not-a-tag':
                    return {'message': 'Not Found'}
                return api(method, path, body)

            with self.assertRaisesRegex(ValueError, 'not an existing tag'):
                selector.dispatch_roi_release(
                    roi_repo='goodrain/roi',
                    roi_workflow='release-from-rainbond.yml',
                    roi_sha=ACTIVE_ROI_SHA,
                    release_tag='v6.13.0-release',
                    manifest_path=manifest_path,
                    expected_manifest_sha256=manifest_sha,
                    public_urls=urls,
                    dispatch_ref='not-a-tag',
                    api=api_missing_tag,
                    watch_run=watch_run,
                    fetch_binary=fetch_binary,
                    buildinfo_runner=buildinfo_runner,
                )

            def api_wrong_commit_tag(method, path, body):
                if method == 'GET' and path == 'repos/goodrain/roi/git/ref/tags/roi-reviewed-wrong':
                    return {'ref': 'refs/tags/roi-reviewed-wrong'}
                if method == 'GET' and path == 'repos/goodrain/roi/commits/roi-reviewed-wrong':
                    return {'sha': LEGACY_ROI_SHA}
                return api(method, path, body)

            with self.assertRaisesRegex(ValueError, 'no longer resolves to reviewed commit'):
                selector.dispatch_roi_release(
                    roi_repo='goodrain/roi',
                    roi_workflow='release-from-rainbond.yml',
                    roi_sha=ACTIVE_ROI_SHA,
                    release_tag='v6.13.0-release',
                    manifest_path=manifest_path,
                    expected_manifest_sha256=manifest_sha,
                    public_urls=urls,
                    dispatch_ref='roi-reviewed-wrong',
                    api=api_wrong_commit_tag,
                    watch_run=watch_run,
                    fetch_binary=fetch_binary,
                    buildinfo_runner=buildinfo_runner,
                )

            # Case 5: CLI requires --dispatch-ref.
            with self.assertRaises(SystemExit):
                selector.main([
                    'dispatch-roi',
                    '--roi-repo', 'goodrain/roi',
                    '--roi-sha', ACTIVE_ROI_SHA,
                    '--tag', 'v6.13.0-release',
                    '--manifest', str(manifest_path),
                    '--public-url-amd64', urls['amd64'],
                    '--public-url-arm64', urls['arm64'],
                ])

    def test_workflows_adopt_new_roi_pin_three_cnb_inputs_and_precompile_freeze_checks(self):
        # release-publish.yml: no --ref main, no strings(TAG), no timestamp lookup, exact ROI pin & 3 CNB inputs.
        publish_raw = (ROOT / '.github/workflows/release-publish.yml').read_text()
        publish = yaml.safe_load(publish_raw)
        self.assertEqual(publish['env']['REVIEWED_ROI_SOURCE_SHA'], ACTIVE_ROI_SHA)
        self.assertEqual(publish['env']['REVIEWED_ROI_DISPATCH_REF'], ACTIVE_ROI_DISPATCH_REF)
        self.assertEqual(selector.ACTIVE_REVIEWED_ROI_SHA, ACTIVE_ROI_SHA)
        self.assertEqual(selector.ACTIVE_REVIEWED_ROI_DISPATCH_REF, ACTIVE_ROI_DISPATCH_REF)
        roi_job = publish['jobs']['roi']
        roi_text = json.dumps(roi_job)
        self.assertNotIn('--ref main', roi_text)
        self.assertNotIn('strings ', roi_text)
        self.assertNotIn('createdAt >=', roi_text)
        self.assertIn('cnb_formal_selector.py dispatch-roi', roi_text)
        self.assertIn('--dispatch-ref \\"$REVIEWED_ROI_DISPATCH_REF\\"', roi_text)
        self.assertIn('cnb_formal_selector.py roi-inputs', roi_text)
        self.assertIn('prepare', roi_job['needs'])
        self.assertIn('publish', roi_job['needs'])
        self.assertTrue({'cnb_manifest_sha256', 'cnb_expected_builder', 'cnb_expected_run'}
                        <= set(publish['jobs']['prepare']['outputs']))

        # cnb-offline-prepare-inputs.yml, cnb-offline-continuation.yml, offline-main-acceptance.yml: new ROI pin.
        prep = yaml.safe_load((ROOT / '.github/workflows/cnb-offline-prepare-inputs.yml').read_text())
        self.assertEqual(prep['env']['REVIEWED_ROI_SOURCE_SHA'], ACTIVE_ROI_SHA)
        cont = yaml.safe_load((ROOT / '.github/workflows/cnb-offline-continuation.yml').read_text())
        self.assertEqual(cont['env']['REVIEWED_ROI_SOURCE_SHA'], ACTIVE_ROI_SHA)
        self.assertTrue({'cnb_manifest_sha256', 'cnb_expected_builder', 'cnb_expected_run'}
                        <= set(cont['jobs']['prepare']['outputs']))
        acc = yaml.safe_load((ROOT / '.github/workflows/offline-main-acceptance.yml').read_text())
        self.assertEqual(acc['jobs']['linux']['env']['REVIEWED_ROI_SOURCE_SHA'], ACTIVE_ROI_SHA)
        self.assertEqual(acc['jobs']['linux']['env']['REVIEWED_ROI_SOURCE_TREE'], ACTIVE_ROI_TREE)

        # Pre-compile verify-frozen wired in release.yml, release-v6.yml, dev-build.yml.
        rel = yaml.safe_load((ROOT / '.github/workflows/release.yml').read_text())
        self.assertTrue(any('cnb_formal_selector.py verify-frozen' in s.get('run', '')
                            for s in rel['jobs']['gate']['steps']))
        rel_v6 = yaml.safe_load((ROOT / '.github/workflows/release-v6.yml').read_text())
        region_steps = rel_v6['jobs']['rainbond-region']['steps']
        vf_idx = next(i for i, s in enumerate(region_steps)
                      if 'cnb_formal_selector.py verify-frozen' in s.get('run', ''))
        build_idx = next(i for i, s in enumerate(region_steps) if s.get('id') == 'build')
        self.assertLess(vf_idx, build_idx)
        dev = yaml.safe_load((ROOT / '.github/workflows/dev-build.yml').read_text())
        dev_steps = dev['jobs']['rainbond-region']['steps']
        dev_vf_idx = next(i for i, s in enumerate(dev_steps)
                          if 'cnb_formal_selector.py verify-frozen' in s.get('run', ''))
        dev_build_idx = next(i for i, s in enumerate(dev_steps) if s.get('id') == 'build')
        self.assertLess(dev_vf_idx, dev_build_idx)


if __name__ == '__main__':
    unittest.main()
