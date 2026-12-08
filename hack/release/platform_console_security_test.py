"""Synthetic receipt boundaries only; no native success or CVE disposition is claimed."""
import copy
import io
import json
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import platform_console_security as console
import platform_scan_evidence as e
from offline_per_run_test import Store


def elf(marker=b''):
    return b'\x7fELF\x02\x01\x01' + b'\0' * 11 + (183).to_bytes(2, 'little') + b'\0' * 44 + marker


SUBJECT = {'role': 'rainbond', 'architecture': 'arm64', 'image': 'docker.io/rainbond/rainbond:v6.13.0-release@sha256:' + 'a' * 64,
           'native_digest': 'sha256:' + 'a' * 64, 'config_digest': 'sha256:' + 'b' * 64, 'source_commit': 'c' * 40}
PRODUCER = {'repository': 'goodrain/rainbond', 'run_id': 500, 'attempt': 1, 'source_sha': 'd' * 40,
            'workflow_path': '.github/workflows/release.yml'}


class ConsoleEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def fixture(self, extra=None, links=None, symlinks=None, modes=None):
        files = {
            'etc/os-release': b'ID=debian\nVERSION_CODENAME=trixie\n',
            'var/lib/dpkg/status': b'Package: fixture\nSource: util-linux\nVersion: 2.41.5-0+deb13u1\nArchitecture: arm64\nStatus: install ok installed\n',
            'var/lib/dpkg/info/fixture.list': b'/usr/bin/mount\n/usr/bin/umount\n',
            'var/lib/dpkg/info/fixture.md5sums': b'0' * 32 + b'  usr/bin/mount\n',
            'usr/bin/mount': elf(b'original mount'), 'usr/bin/umount': elf(b'original umount'),
        }
        files.update(extra or {})
        archive = self.base / 'root.tar'
        directories = {'.'}
        for name in files:
            directories.update(str(p) for p in PurePosixPath(name).parents if str(p) != '.')
        with tarfile.open(archive, 'w') as tf:
            for name in sorted(directories):
                row = tarfile.TarInfo(name); row.type = tarfile.DIRTYPE; row.mode = 0o755; tf.addfile(row)
            for name, body in files.items():
                row = tarfile.TarInfo(name); row.size = len(body); row.mode = (modes or {}).get(name,0o4755 if name.endswith(('/mount', '/umount')) else 0o755)
                tf.addfile(row, io.BytesIO(body))
            for name, target in (links or {}).items():
                row = tarfile.TarInfo(name); row.type = tarfile.LNKTYPE; row.linkname = target; row.mode = 0o755; tf.addfile(row)
            for name,target in(symlinks or{}).items():
                row=tarfile.TarInfo(name);row.type=tarfile.SYMTYPE;row.linkname=target;row.mode=0o777;tf.addfile(row)
        root = self.base / 'root'
        inventory = e.materialize(archive, root)
        metadata = {'schema_version': 1, 'kind': 'rainbond-original-rootfs-tar-metadata', 'subject': SUBJECT,
                    'merged_tar_sha256': e.file_sha(archive), 'merged_tree_sha256': inventory['tree_sha256'],
                    'entries': inventory['archive_metadata_entries'], 'entries_sha256': e.sha(e.canonical(inventory['archive_metadata_entries']))}
        text = ('Class: ELF64\nMachine: AArch64\n 0x (NEEDED) Shared library: [libc.so.6]\n'
                ' 1: 0 0 FUNC GLOBAL DEFAULT UND perm_copy_fd@ACL_1.1 (2)\n'
                ' 2: 0 0 FUNC WEAK DEFAULT UND fchmodat_compat@ACL_1.0 (3)\n')
        def command(*args, **kwargs):
            self.assertTrue(set(kwargs['env']) <= {'PATH', 'LC_ALL'})
            name=Path(args[0][-1]).name
            suffix=' 0x (SONAME) Library soname: [libsqlite3.so.0]\n' if name.startswith('libsqlite3') else ''
            value=text+suffix
            if name.startswith('_sqlite3'):value=value.replace('[libc.so.6]','[libsqlite3.so.0]')
            return SimpleNamespace(stdout=value, returncode=0)
        with patch.object(console.scope_api.shutil, 'which', return_value='/trusted/readelf'), patch.object(console.scope_api.subprocess, 'run', side_effect=command):
            scope = console.collect(root, SUBJECT, metadata)
        return root, metadata, scope

    def raw(self, advisory=console.NCURSES):
        return {'SchemaVersion': 2, 'Results': [{'Target': 'Debian', 'Class': 'os-pkgs', 'Type': 'debian',
                'Vulnerabilities': [{'VulnerabilityID': advisory, 'PkgName': 'ncurses-bin', 'InstalledVersion': '6.5+20250216-2',
                                     'Severity': 'HIGH', 'PkgIdentifier': {'PURL': 'pkg:deb/debian/ncurses-bin@6.5'}, 'Layer': {'DiffID': 'sha256:' + 'e' * 64}}]}]}

    # capability_id: rainbond.release.console-os-native-evidence-boundaries
    def test_original_4755_is_preserved_as_data_and_perm_copy_fd_is_not_filtered(self):
        root, metadata, scope = self.fixture()
        self.assertEqual((root / 'usr/bin/mount').stat().st_mode & 0o7777, 0o755)
        row = next(r for r in scope['all_ELF_files'] if r['path'] == 'usr/bin/mount')
        self.assertEqual(row['source_export']['mode'], 0o4755)
        self.assertIn('perm_copy_fd@ACL_1.1', row['undefined_symbols'])
        self.assertIn('perm_copy_fd@ACL_1.1', row['ACL_interface_symbols'])
        self.assertIn('fchmodat_compat@ACL_1.0', row['undefined_symbols'])
        self.assertFalse(scope['application_or_collected_ELF_executed'])
        result = console.inspect_candidate(SUBJECT, scope, metadata, [(self.raw(), 'f' * 64)])
        self.assertEqual(result['ACL_status'], 'conditional_unknown_consumers')

    def test_missing_native_authority_keeps_real_raw_rows_unknown_and_unchanged(self):
        _, metadata, scope = self.fixture()
        raw = self.raw(); before = copy.deepcopy(raw)
        result = console.inspect_candidate(SUBJECT, scope, metadata, [(raw, e.sha(e.canonical(raw)))])
        self.assertEqual(result['status'], 'unknown'); self.assertIsNone(result['final_disposition'])
        self.assertIn('original_native_build_and_final_loader_captures_missing', result['missing_or_unreviewed'])
        self.assertEqual(raw, before)
        self.assertTrue(e.problems(raw))

    def test_scope_body_header_and_complete_elf_census_tampering_is_rejected(self):
        _, metadata, scope = self.fixture()
        for mutation in ('body', 'mode', 'elf', 'subject'):
            value = copy.deepcopy(scope)
            if mutation == 'body': next(r for r in value['complete_rootfs_inventory'] if r['path'] == 'usr/bin/mount')['sha256'] = '0' * 64
            elif mutation == 'mode': next(r for r in value['complete_rootfs_inventory'] if r['path'] == 'usr/bin/mount')['export']['mode'] = 0o755
            elif mutation == 'elf': value['all_ELF_files'].pop()
            else: value['subject']['config_digest'] = 'sha256:' + '0' * 64
            with self.subTest(mutation=mutation), self.assertRaises(ValueError): console.validate_scope(value, SUBJECT, metadata)

    def test_parsed_in_image_json_cannot_replace_original_bytes(self):
        path = console.PROVENANCE['sqlite']; raw = b'{"build": {"os": "Linux"}}\n'
        _, metadata, scope = self.fixture({path: raw})
        scope['installer_provenance']['sqlite']['value']['build']['os'] = 'Darwin'
        with self.assertRaisesRegex(ValueError, 'provenance file differs'): console.validate_scope(scope, SUBJECT, metadata)

    def test_raw_row_join_retains_duplicates_purl_layer_and_exact_cve_year(self):
        raw = self.raw(); raw['Results'][0]['Vulnerabilities'].append(copy.deepcopy(raw['Results'][0]['Vulnerabilities'][0]))
        rows = console.raw_rows(raw, 'f' * 64)
        self.assertEqual(len(rows), 2); self.assertNotEqual(rows[0]['pointer'], rows[1]['pointer'])
        self.assertEqual(rows[0]['finding']['Layer'], raw['Results'][0]['Vulnerabilities'][0]['Layer'])
        self.assertEqual(console.raw_rows(self.raw('CVE-2026-69720'), 'f' * 64), [])
        self.assertTrue(e.problems(self.raw('CVE-2026-69720')))

    def test_unexamined_or_packed_payload_keeps_condition_unknown(self):
        _, metadata, scope = self.fixture({'opt/unknown.par': b'PAR::Packer\x00Archive::Tar\x00_read_tar'})
        result = console.inspect_candidate(SUBJECT, scope, metadata, [(self.raw('CVE-2026-9538'), 'f' * 64)])
        self.assertEqual(result['status'], 'unknown')
        self.assertTrue(any('packed' in reason or 'Archive_Tar' in reason for reason in result['missing_or_unreviewed']))

    def native_fixture(self, include=True):
        store = {}
        artifacts = Store(self.base / 'native-artifacts')
        artifacts.run(PRODUCER['run_id'], head=PRODUCER['source_sha'])
        self.native_artifacts = artifacts
        def put(value, name, *, size=None):
            body = e.canonical(value); store[name] = body
            if size is not None:
                # Bounded JSON whitespace exercises large capture I/O without a native build.
                self.assertGreaterEqual(size, len(body))
                body = body.ljust(size, b' '); store[name] = body
            return artifacts.add('original-console-native', {name: body}, run=PRODUCER['run_id'])[name]
        capture = {'producer': PRODUCER, 'job_id': 700, 'subject': console.image_binding(SUBJECT),
                   'capture_kind': 'independent-build-output', 'record': {'fixture': True},
                   'source_helpers':json.loads(Path(console.__file__).with_name('console-os-source-helpers.json').read_text())['sqlite'],
                   'capture_recipe_sha256':'3'*64,
                   'output_files':[{'path':'fixture','sha256':'f'*64,'size':64,'ELF_class':2,'ELF_machine':183}]}
        build = put(capture, 'sqlite-build.json')
        bundle = {**capture, 'schema_version': 1, 'kind': 'rainbond-console-native-security-evidence', 'source_tree': 'a' * 40,
                  'original_dockerfile_sha256': '1' * 64, 'actual_dockerfile_sha256': '2' * 64,
                  'build_records': {'sqlite': build}}
        bundle_ref = put(bundle, 'console-os-evidence-arm64.json')
        part = {'kind': 'rainbond-platform-native-part', 'producer': PRODUCER, 'job_id': 700, 'role': 'rainbond', 'architecture': 'arm64',
                'checkout': {'kind': 'git', 'repository': 'https://github.com/goodrain/rainbond-console', 'commit': SUBJECT['source_commit']},
                'original_dockerfile_sha256': '1' * 64, 'actual_dockerfile_sha256': '2' * 64, 'console_inputs': {'fixture': 'approved assets'}}
        proof = {'producer': PRODUCER, 'native_parts': {'rainbond/arm64': put(part, 'native.json')},'metadata':{bundle_ref['sha256']:bundle_ref}if include else{}}
        return proof, store, artifacts.reader.read, put

    def static_capture_fixture(self, size=None):
        with tempfile.TemporaryDirectory(dir=self.base) as directory, patch.object(self, 'base', Path(directory)):
            _, metadata, scope = self.fixture()
        proof, store, read, put = self.native_fixture()
        capture = {'producer': PRODUCER, 'job_id': 700, 'subject': console.image_binding(SUBJECT),
                   'capture_kind': 'final-static-rootfs', 'scope': scope, 'archive_metadata': metadata}
        static = put(capture, 'physical.json', size=size)
        bundle = json.loads(store['console-os-evidence-arm64.json'])
        bundle['static_scope'] = static
        ref = put(bundle, 'console-os-evidence-arm64.json'); proof['metadata'] = {ref['sha256']: ref}
        return proof, store, read.__self__, put, static

    # capability_id: rainbond.release.console-os-native-evidence-boundaries
    def test_static_capture_passes_its_declared_bound_through_actual_resolver(self):
        for size in (32505856, 32768000, 32 * 1024**2):
            with self.subTest(size=size):
                proof, _, reader, _, ref = self.static_capture_fixture(size)
                self.assertTrue(console.c.validate_ref(ref, max_bytes=32 * 1024**2))
                with self.assertRaisesRegex(ValueError, 'immutable ref exceeds bounded format'):
                    reader.read(ref)
                self.assertEqual(len(reader.read(ref, file_limit=32 * 1024**2)), size)
                with patch.object(reader, 'read', wraps=reader.read) as actual_read:
                    native = console.original_native(proof, SUBJECT, reader.read, {'rainbond/arm64': 700})
                self.assertEqual(native['physical']['capture_kind'], 'final-static-rootfs')
                calls = {call.args[0]['file']: call.kwargs for call in actual_read.call_args_list}
                self.assertEqual(calls['native.json'], {})
                self.assertEqual(calls['console-os-evidence-arm64.json'], {'file_limit': 4 * 1024**2})
                self.assertEqual(calls['sqlite-build.json'], {'file_limit': 4 * 1024**2})
                self.assertEqual(calls['physical.json'], {'file_limit': 32 * 1024**2})
                # A successful large capture must not widen the Resolver's default, even when cached.
                self.assertEqual(console.c.MAX_META, 8 * 1024**2)
                with self.assertRaisesRegex(ValueError, 'immutable ref exceeds bounded format'):
                    reader.read(ref)

    def test_static_capture_over_32mib_is_rejected_before_reading(self):
        proof, store, reader, put, ref = self.static_capture_fixture()
        ref['size'] = 32 * 1024**2 + 1
        bundle = json.loads(store['console-os-evidence-arm64.json']); bundle['static_scope'] = ref
        envelope = put(bundle, 'console-os-evidence-arm64.json'); proof['metadata'] = {envelope['sha256']: envelope}
        with patch.object(reader, 'read', wraps=reader.read) as actual_read:
            with self.assertRaisesRegex(ValueError, 'immutable ref exceeds bounded format'):
                console.original_native(proof, SUBJECT, reader.read, {'rainbond/arm64': 700})
        self.assertNotIn('physical.json', [call.args[0]['file'] for call in actual_read.call_args_list])

    def test_small_captures_keep_4mib_and_native_part_keeps_reader_default(self):
        for kind in ('envelope', 'build', 'runtime', 'native'):
            with self.subTest(kind=kind):
                proof, store, read, put = self.native_fixture(); reader = read.__self__
                bundle = json.loads(store['console-os-evidence-arm64.json'])
                if kind == 'native':
                    ref = put(json.loads(store['native.json']), 'native.json', size=8 * 1024**2 + 1)
                    proof['native_parts']['rainbond/arm64'] = ref
                elif kind == 'envelope':
                    ref = put(bundle, 'console-os-evidence-arm64.json', size=4 * 1024**2 + 1)
                    proof['metadata'] = {ref['sha256']: ref}
                else:
                    capture = json.loads(store['sqlite-build.json'])
                    if kind == 'runtime': capture['capture_kind'] = 'final-native-runtime'
                    ref = put(capture, kind + '.json', size=4 * 1024**2 + 1)
                    if kind == 'build': bundle['build_records']['sqlite'] = ref
                    else: bundle['final_runtime'] = ref
                    envelope = put(bundle, 'console-os-evidence-arm64.json'); proof['metadata'] = {envelope['sha256']: envelope}
                if kind != 'native': self.assertEqual(len(reader.read(ref)), ref['size'])
                with self.assertRaisesRegex(ValueError, 'immutable ref exceeds bounded format'):
                    console.original_native(proof, SUBJECT, reader.read, {'rainbond/arm64': 700})

    def test_actual_resolver_static_capture_keeps_integrity_and_authority_checks(self):
        for field in ('sha256', 'size', 'repository', 'run_id', 'attempt', 'producer', 'job_id', 'subject', 'source_recipe', 'source_commit'):
            with self.subTest(field=field):
                proof, store, reader, put, ref = self.static_capture_fixture()
                if field == 'sha256': ref['sha256'] = '0' * 64
                elif field == 'size': ref['size'] += 1
                elif field in ('repository', 'run_id', 'attempt'):
                    ref[field] = 'other/repository' if field == 'repository' else ref[field] + 1
                elif field in ('source_recipe', 'source_commit'):
                    part = json.loads(store['native.json'])
                    if field == 'source_recipe': part['actual_dockerfile_sha256'] = '0' * 64
                    else: part['checkout']['commit'] = '0' * 40
                    proof['native_parts']['rainbond/arm64'] = put(part, 'native.json')
                else:
                    capture = json.loads(store['physical.json'])
                    if field == 'producer': capture['producer']['source_sha'] = '0' * 40
                    elif field == 'job_id': capture['job_id'] += 1
                    else: capture['subject']['config_digest'] = 'sha256:' + '0' * 64
                    ref = put(capture, 'physical.json')
                bundle = json.loads(store['console-os-evidence-arm64.json']); bundle['static_scope'] = ref
                envelope = put(bundle, 'console-os-evidence-arm64.json'); proof['metadata'] = {envelope['sha256']: envelope}
                with self.assertRaises(ValueError):
                    console.original_native(proof, SUBJECT, reader.read, {'rainbond/arm64': 700})

    def test_same_original_producer_is_required_and_console_recipe_rewrite_is_allowed(self):
        proof, store, read, put = self.native_fixture()
        value = console.original_native(proof, SUBJECT, read, {'rainbond/arm64': 700})
        self.assertEqual(value['build_records']['sqlite'], {'fixture': True})
        self.assertIsNone(value['runtime'])
        with self.assertRaises(ValueError): console.original_native(proof, SUBJECT, read, {'rainbond/arm64': 701})
        value = json.loads(store['console-os-evidence-arm64.json']); value['subject']['config_digest'] = 'sha256:' + '0' * 64
        changed = put(value, 'console-os-evidence-arm64.json');proof['metadata']={changed['sha256']:changed}
        with self.assertRaises(ValueError): console.original_native(proof, SUBJECT, read, {'rainbond/arm64': 700})

    def test_old_native_part_without_new_capture_is_missing_not_success(self):
        proof, _, read, _ = self.native_fixture(include=False)
        self.assertIsNone(console.original_native(proof, SUBJECT, read, {'rainbond/arm64': 700}))

    def test_other_attempt_and_self_provenance_cannot_be_build_authority(self):
        for mutation in ('attempt', 'self', 'sha'):
            proof, store, read, put = self.native_fixture()
            part = json.loads(store['native.json']); bundle = json.loads(store['console-os-evidence-arm64.json'])
            if mutation == 'attempt': next(iter(proof['metadata'].values()))['attempt'] = 2
            elif mutation == 'sha': next(iter(proof['metadata'].values()))['sha256'] = '0' * 64
            else:
                record = json.loads(store['sqlite-build.json']); record['capture_kind'] = 'copied-from-image-provenance'
                bundle['build_records']['sqlite'] = put(record, 'sqlite-build.json')
                ref=put(bundle, 'console-os-evidence-arm64.json');proof['metadata']={ref['sha256']:ref}
            proof['native_parts']['rainbond/arm64'] = put(part, 'native.json')
            with self.subTest(mutation=mutation), self.assertRaises(ValueError): console.original_native(proof, SUBJECT, read, {'rainbond/arm64': 700})

    def test_sqlite_mac_record_and_unbound_venv_are_rejected(self):
        _, _, scope = self.fixture()
        record = {'source_archive_sha256': console.SQLITE_ARCHIVE, 'version': '3.54.1', 'source_id': 'fixture',
                  'build': {'os': 'Darwin', 'architecture': 'arm64'}}
        with self.assertRaises((ValueError, KeyError)):
            console.source_inputs('sqlite', record, {'build': record['build']}, scope, 'arm64')
        with self.assertRaises((ValueError, KeyError)):
            console.runtime_inputs(scope, {'build_records': {'sqlite': record}, 'runtime': {'sqlite': {'global': {}}}}, 'arm64')

    def test_actual_sqlite_schema_matches_bytes_but_still_does_not_clear_without_native_runtime(self):
        library=elf(b'sqlite3_sourceid fixed-library');cli=elf(b'sqlite3_sourceid fixed-cli')
        files={'usr/local/lib/libsqlite3.so.fixture':library,'usr/lib/libsqlite3.so.old-name':library,
               'usr/bin/sqlite3':cli,'usr/local/bin/sqlite3':cli}
        _,metadata,scope=self.fixture(files,symlinks={'usr/local/lib/libsqlite3.so':'libsqlite3.so.fixture','usr/local/lib/libsqlite3.so.0':'libsqlite3.so.fixture'},modes={'usr/lib/libsqlite3.so.old-name':0o644})
        record=json.loads(Path(console.__file__).with_name('console-sqlite-source-identity.json').read_text())
        build={'os':'Linux','architecture':'aarch64','actual_version':'3.54.1','actual_source_id':record['source_id'],
               'compiler':'fixture compiler','actual_compile_options':['ENABLE_SESSION'],'source_was_not_patched':True,
               'parser_generated_with_update_limit':True,'generated_sqlite3_c_sha256':'f'*64,
               'library_filename':'libsqlite3.so.fixture','shared_library_sha256':e.sha(library),'cli_sha256':e.sha(cli)}
        build.update(shared_library_size=len(library),cli_size=len(cli),payload_files={
            'bin/sqlite3':{'sha256':e.sha(cli),'size':len(cli),'mode':0o755},
            'lib/libsqlite3.so.fixture':{'sha256':e.sha(library),'size':len(library),'mode':0o755},
            'lib/libsqlite3.so':{'symlink':'libsqlite3.so.fixture'},'lib/libsqlite3.so.0':{'symlink':'libsqlite3.so.fixture'}})
        record['build']=build
        installed={**record,'new_shared_library_sha256':e.sha(library),'new_cli_sha256':e.sha(cli),
                   'repaired_distro_files':[{'package_owner':'libsqlite3-0','path':'/usr/lib/libsqlite3.so.old-name',
                     'before_sha256':'d'*64,'after_sha256':e.sha(library),'dpkg_version_metadata_changed':False,'mode':0o644}]}
        console.source_inputs('sqlite',record,installed,scope,'arm64')
        # This is a synthetic source-schema check, never a real trusted capture or fixed decision.
        result=console.inspect_candidate(SUBJECT,scope,metadata,[(self.raw(next(iter(console.SQLITE))),'f'*64)])
        self.assertEqual(result['status'],'unknown');self.assertIsNone(result['final_disposition'])
        for change in ('archive','Darwin','CLI'):
            altered=copy.deepcopy(record);actual=copy.deepcopy(installed);view=copy.deepcopy(scope)
            if change=='archive':altered['source_archive_sha256']='0'*64
            elif change=='Darwin':altered['build']['os']='Darwin';actual['build']['os']='Darwin'
            else:next(r for r in view['complete_rootfs_inventory']if r['path']=='usr/bin/sqlite3')['sha256']='0'*64
            with self.subTest(change=change),self.assertRaises((ValueError,KeyError)):
                console.source_inputs('sqlite',altered,actual,view,'arm64')

    def test_util_bad_signature_and_ncurses_wrong_year_do_not_match_schema(self):
        _,_,scope=self.fixture()
        source={'archive_sha256':console.UTIL_ARCHIVE,'version':'2.41.6','authenticated_signing_fingerprint':console.UTIL_SIGNER,
                'source_was_patched':False,'signature_verification_log':'[GNUPG:] NO_PUBKEY X\n','signature_log_sha256':e.sha(b'[GNUPG:] NO_PUBKEY X\n')}
        record={'source':source,'architecture':'arm64','mount_or_namespace_command_executed':False,
                'baseline_sha256':e.file_sha(Path(console.__file__).with_name('console-util-baseline-components.json')),
                'compiler':'fixture','config_h_sha256':'a'*64,'dpkg_buildflags_sha256':'b'*64}
        with self.assertRaisesRegex(ValueError,'strict util source signature'):
            console.source_inputs('util',record,{'build':record,'mount_or_namespace_command_executed':False},scope,'arm64')
        lock=json.loads(Path(console.__file__).with_name('console-ncurses-source-lock.json').read_text())
        n={'CVE':'CVE-2026-69720','architecture':'arm64','source':{'lock':lock}}
        with self.assertRaises((ValueError,KeyError)):
            console.source_inputs('ncurses',n,{'build':n},scope,'arm64')

    def test_component_markers_or_empty_classifications_never_produce_absence(self):
        _, metadata, scope = self.fixture({'usr/lib/libsystemd.so.0': elf(b'org.freedesktop.home1')})
        native = {'build_records': {}, 'runtime': {'components': {}}}
        result = console.inspect_candidate(SUBJECT, scope, metadata, [(self.raw('CVE-2026-16742'), 'f' * 64)], native)
        self.assertEqual(result['status'], 'unknown'); self.assertIsNone(result['final_disposition'])
        self.assertEqual(result['component_checks']['CVE-2026-16742'], 'unknown_incomplete_component_capture')

    def test_current_publication_gate_still_blocks_every_target_cve_even_with_ready_true(self):
        import platform_runtime_security as gate
        from platform_runtime_security_test import PlatformSecurityTests
        for advisory in console.REVIEWED:
            proof,_,value,raws=PlatformSecurityTests().fixture()
            row=next(r for r in value['subjects']if r['subject']['role']=='rainbond')
            ref=row['raw']['image'];raw=json.loads(raws[ref['file']])
            raw['Results'].append(self.raw(advisory)['Results'][0])
            body=e.canonical(raw);raws[ref['file']]=body;ref.update(sha256=e.sha(body),size=len(body))
            row.update(ready=True,issues=[])
            with self.subTest(advisory=advisory),self.assertRaises(ValueError):
                gate.validate(value,proof,{'file_sha256':'f'*64},raws.__getitem__)

    def complete_sqlite_receipt(self, static_size=None):
        library=elf(b'sqlite3_sourceid compiled-fixture');cli=elf(b'sqlite3_sourceid cli-fixture')
        python=elf(b'python-fixture');extension=elf(b'sqlite3_open_v2 consumer')
        status=(b'Package: libsqlite3-0\nSource: sqlite3\nVersion: 3.46.1-7+deb13u2\nArchitecture: arm64\nStatus: install ok installed\n')
        record=json.loads(Path(console.__file__).with_name('console-sqlite-source-identity.json').read_text())
        options=['ENABLE_FTS3','ENABLE_FTS4','ENABLE_FTS5','ENABLE_SESSION','ENABLE_PREUPDATE_HOOK','ENABLE_UPDATE_DELETE_LIMIT',
                 'ENABLE_COLUMN_METADATA','ENABLE_LOAD_EXTENSION','MAX_VARIABLE_NUMBER=250000']
        build={'os':'Linux','architecture':'aarch64','actual_version':'3.54.1','actual_source_id':record['source_id'],'compiler':'synthetic fixture',
               'actual_compile_options':options,'source_was_not_patched':True,'parser_generated_with_update_limit':True,
               'generated_sqlite3_c_sha256':'f'*64,'library_filename':'libsqlite3.so.fixture','shared_library_sha256':e.sha(library),'cli_sha256':e.sha(cli)}
        build.update(shared_library_size=len(library),cli_size=len(cli),payload_files={
            'bin/sqlite3':{'sha256':e.sha(cli),'size':len(cli),'mode':0o755},
            'lib/libsqlite3.so.fixture':{'sha256':e.sha(library),'size':len(library),'mode':0o755},
            'lib/libsqlite3.so':{'symlink':'libsqlite3.so.fixture'},'lib/libsqlite3.so.0':{'symlink':'libsqlite3.so.fixture'}})
        record['build']=build
        installed={**record,'new_shared_library_sha256':e.sha(library),'new_cli_sha256':e.sha(cli),
             'repaired_distro_files':[{'package_owner':'libsqlite3-0','path':'/usr/lib/libsqlite3.so.old','before_sha256':'d'*64,
                 'after_sha256':e.sha(library),'dpkg_version_metadata_changed':False,'mode':0o644}]}
        body=json.dumps(installed).encode()
        _,metadata,scope=self.fixture({'usr/local/lib/libsqlite3.so.fixture':library,'usr/lib/libsqlite3.so.old':library,
               'usr/bin/sqlite3':cli,'usr/local/bin/sqlite3':cli,'usr/local/bin/python':python,
               'app/ui/py_venv/bin/python':python,'usr/local/lib/_sqlite3.fixture.so':extension,'var/lib/dpkg/status':status,console.PROVENANCE['sqlite']:body},symlinks={'usr/local/lib/libsqlite3.so':'libsqlite3.so.fixture','usr/local/lib/libsqlite3.so.0':'libsqlite3.so.fixture'},modes={'usr/lib/libsqlite3.so.old':0o644})
        identity={'sqlite_version':'3.54.1','source_id':record['source_id'],'compile_options':options,'executable':'/usr/local/bin/python',
                  'executable_sha256':e.sha(python),'extension_path':'/usr/local/lib/_sqlite3.fixture.so','extension_sha256':e.sha(extension),
                  'fresh_actual_image_loaded_libraries':[{'path':'/usr/local/lib/libsqlite3.so.fixture','sha256':e.sha(library)}],
                  'actual_dpkg_status_sha256':scope['dpkg_status_sha256'],'loader_environment':{},
                  'feature_result':{'ordinary_SQL_WAL_FTS_session_flags_URI_backup_passed':True,'actual_loaded_library_version_checked':True}}
        runtime={'sqlite':{'global':identity,'venv':{**identity,'executable':'/app/ui/py_venv/bin/python'},
                 'feature_result':{'ordinary_SQL_WAL_FTS_session_flags_URI_backup_passed':True,'actual_loaded_library_version_checked':True,
                                   'Django_schema_JSON_CRUD_passed':True,'customer_data_or_service_used':False},
                 'legacy_WAL_result':{'bidirectional_existing_WAL':True,'native_session_changeset_roundtrip':True,'synthetic_saved_parameter_preservation':True}}}
        proof,store,read,put=self.native_fixture();common={'producer':PRODUCER,'job_id':700,'subject':console.image_binding(SUBJECT)}
        build_capture=json.loads(store['sqlite-build.json']);build_capture['record']=record
        build_capture['output_files']=[{'path':name,'sha256':e.sha(body),'size':len(body),'ELF_class':2,'ELF_machine':183}for name,body in [('lib',library),('cli',cli)]]
        bundle=json.loads(store['console-os-evidence-arm64.json']);bundle['build_records']['sqlite']=put(build_capture,'sqlite-build.json')
        bundle['final_runtime']=put({**common,'capture_kind':'final-native-runtime',**runtime},'runtime.json')
        bundle['static_scope']=put({**common,'capture_kind':'final-static-rootfs','scope':scope,'archive_metadata':metadata},'physical.json',size=static_size)
        part=json.loads(store['native.json']);ref=put(bundle,'console-os-evidence-arm64.json');proof['metadata']={ref['sha256']:ref}
        proof['native_parts']['rainbond/arm64']=put(part,'native.json')
        native=console.original_native(proof,SUBJECT,read,{'rainbond/arm64':700})
        self.original_native_fixture=(proof,read)
        raw=self.raw(next(iter(console.SQLITE)));finding=raw['Results'][0]['Vulnerabilities'][0]
        finding.update(PkgName='libsqlite3-0',InstalledVersion='3.46.1-7+deb13u2',SrcName='sqlite3')
        return scope,metadata,native,raw

    def test_complete_original_native_receipt_qualifies_exact_row_and_tampering_blocks(self):
        scope,metadata,native,raw=self.complete_sqlite_receipt();original=copy.deepcopy(raw);checksum=e.sha(e.canonical(raw))
        assessment=console.inspect_candidate(SUBJECT,scope,metadata,[(raw,checksum)],native)
        self.assertEqual(assessment['status'],'qualified',assessment['missing_or_unreviewed'])
        self.assertEqual(assessment['decisions'][0]['decision'],'source_fixed')
        self.assertEqual(console.remaining_problems(raw,checksum,e.problems(raw),assessment),[])
        self.assertEqual(raw,original)
        for mutation in ('venv','loader','output','physical','source'):
            value=copy.deepcopy(native)
            if mutation=='venv':value['runtime']['sqlite']['venv']['fresh_actual_image_loaded_libraries'][0]['sha256']='0'*64
            elif mutation=='loader':value['runtime']['sqlite']['global']['loader_environment']={'LD_LIBRARY_PATH':'/temporary-build'}
            elif mutation=='output':value['build_outputs']['sqlite'][0]['size']+=1
            elif mutation=='physical':value['physical']['scope']['complete_rootfs_inventory'][0]['export']['uid']=123
            else:value['build_records']['sqlite']['source_archive_sha256']='0'*64
            checked=console.inspect_candidate(SUBJECT,scope,metadata,[(raw,checksum)],value)
            with self.subTest(mutation=mutation):
                self.assertEqual(checked['decisions'][0]['decision'],'unknown')
                self.assertTrue(console.remaining_problems(raw,checksum,e.problems(raw),checked))

    def test_full_publication_recomputes_complete_os_receipt_and_rejects_sidecar_tamper(self):
        import platform_runtime_security as gate
        from platform_runtime_security_test import PlatformSecurityTests
        proof,oci_reader,value,raws=PlatformSecurityTests().fixture()
        row=next(r for r in value['subjects']if r['subject']['role']=='rainbond'and r['subject']['architecture']=='arm64')
        with patch(__name__+'.SUBJECT',row['subject']),patch(__name__+'.PRODUCER',proof['producer']):
            scope,metadata,native,reported=self.complete_sqlite_receipt(static_size=32768000)
            def save(data,name):
                body=e.canonical(data);raws[name]=body;return {'file':name,'sha256':e.sha(body),'size':len(body)}
            original=json.loads(raws[row['raw']['image']['file']]);original['Results']=reported['Results']
            original['Results'][0]['Packages']=[{'Name':'libsqlite3-0','Version':'3.46.1-7+deb13u2'}]
            physical={'SchemaVersion':2,'ArtifactType':'filesystem','Results':original['Results']}
            row['raw']['image']=save(original,'qualified-image.json');row['raw']['physical-rootfs']=save(physical,'qualified-rootfs.json')
            row['OS_packages']=[{'name':'libsqlite3-0','version':'3.46.1-7+deb13u2'}]
            row['OS_databases']=[{'path':'var/lib/dpkg/status','sha256':scope['dpkg_status_sha256']}]
            row.update(merged_tar_sha256=metadata['merged_tar_sha256'],merged_tree_sha256=metadata['merged_tree_sha256'],
                       physical_file_count=sum(r['path']!='.'for r in metadata['entries']))
            row['archive_metadata']=save(metadata,'qualified-metadata.json')
            assessment=console.inspect_candidate(row['subject'],scope,metadata,[(original,row['raw']['image']['sha256']),(physical,row['raw']['physical-rootfs']['sha256'])],native)
            row['console_os_inputs']={'scope':save(scope,'qualified-scope.json'),'assessment':assessment}
            original_proof,read_native=self.original_native_fixture
            proof['native_parts']=original_proof['native_parts'];proof['metadata'].update(original_proof['metadata'])
            reference={'file_sha256':'f'*64,'offline_inputs':{'platform':{'native_jobs':{'rainbond/arm64':700}}}}
            self.assertTrue(gate.validate(value,proof,reference,raws.__getitem__,read_native))
            artifacts=self.native_artifacts
            artifacts.run(PRODUCER['run_id'],head=PRODUCER['source_sha'],jobs=[{'id':90,'name':'images','run_id':500,
                'run_attempt':1,'head_sha':PRODUCER['source_sha'],'status':'completed','conclusion':'success'}])
            for ref in proof['metadata'].values():
                if ref['kind']=='https':artifacts.https[ref['url']]=oci_reader.read(ref)
            artifacts.add(gate.ARTIFACT.format(**PRODUCER),{'platform-security.json':e.canonical(value),**raws},run=PRODUCER['run_id'])
            self.assertEqual(gate.verify_publication(reference,proof,artifacts.reader)['file'],'platform-security.json')
            row['console_os_inputs']['assessment']['decisions'][0]['finding']['Layer']={'DiffID':'sha256:'+'0'*64}
            with self.assertRaises(ValueError):gate.validate(value,proof,reference,raws.__getitem__,read_native)


if __name__ == '__main__':
    unittest.main()
