"""Guard the audited native BuildKit repair and its immutable evidence."""
import copy
import hashlib
import io
import json
from pathlib import Path
import struct
import tarfile
import tempfile
import unittest
from unittest import mock

import buildkit_repair as repair

HERE = Path(__file__).resolve().parent


def lock_fixture():
    return {'buildkit': {'image': repair.BASE_IMAGE, 'version': '0.35.1',
                         'repair': {'recipe_version': '0.35.1-rainbond.1',
                                    'recipe_sha256': hashlib.sha256((HERE / 'buildkit-remediation.json').read_bytes()).hexdigest(),
                                    'go_image': 'docker.io/library/golang:1.27.5-alpine3.24@sha256:' + 'a' * 64}}}


def elf(arch):
    data = bytearray(64)
    data[:6] = b'\x7fELF\x02\x01'
    struct.pack_into('<H', data, 18, 62 if arch == 'amd64' else 183)
    struct.pack_into('<H', data, 54, 56)
    return bytes(data)


class RepairTests(unittest.TestCase):
    def test_native_and_lock_fail_before_external_calls_or_work_directory_creation(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder) / 'not-created'
            invalid = []
            for path, value in [('version', '0.36.0'), ('image', 'moby/buildkit:latest')]:
                lock = lock_fixture(); lock['buildkit'][path] = value; invalid.append(lock)
            for key, value in [('recipe_version', 'arbitrary'), ('recipe_sha256', '0' * 64),
                               ('go_image', 'golang:1.27.5-alpine3.24'),
                               ('go_image', 'evil.test/compiler@sha256:' + 'a' * 64)]:
                lock = lock_fixture(); lock['buildkit']['repair'][key] = value; invalid.append(lock)
            invalid += [{}, {'buildkit': {}}]
            with mock.patch.object(repair, 'native_architecture', return_value='amd64'), mock.patch.object(repair, 'checked') as call:
                for lock in invalid:
                    with self.subTest(lock=lock), self.assertRaises(ValueError):
                        repair.build(lock, 'amd64', work, '127.0.0.1:5000/cnb/buildkit:test')
                with self.assertRaises(ValueError):
                    repair.build(lock_fixture(), 'arm64', work, '127.0.0.1:5000/cnb/buildkit:test')
                for target in ('', '-other', 'rainbond/buildkit', 'docker.io/rainbond/buildkit:latest;echo x',
                               'https://registry.test/image:tag', 'docker.io/rainbond/buildkit@sha256:' + 'a' * 64):
                    with self.subTest(target=target), self.assertRaises(ValueError):
                        repair.build(lock_fixture(), 'amd64', work, target)
                call.assert_not_called()
                self.assertFalse(work.exists())

    def test_recipe_is_exact_public_data_and_rejects_modified_sources_modules_or_apks(self):
        recipe = repair.load_recipe()
        self.assertEqual(recipe['base_image'], repair.BASE_IMAGE)
        self.assertEqual(set(recipe['sources']), {'buildkit', 'runc', 'cni'})
        self.assertEqual(len(recipe['apks']['amd64']), 6)
        self.assertNotIn('/private/', json.dumps(recipe))
        for mutate in (lambda x: x['sources']['runc'].update(commit='b' * 40),
                       lambda x: x['modules']['runc'].update(version='v0.55.0'),
                       lambda x: x['apks']['amd64'][0].update(url='https://evil.test/package.apk'),
                       lambda x: x.update(recipe_version='0.36.0')):
            changed = copy.deepcopy(recipe); mutate(changed)
            with self.subTest(recipe=changed), self.assertRaises(ValueError):
                repair.validate_recipe(changed)

    def test_compiler_recipe_preserves_features_and_uses_real_checksums_vendor_and_honest_version(self):
        recipe = repair.load_recipe()
        text = repair.compiler_script(recipe)
        self.assertIn('go mod vendor', text)
        self.assertIn('go mod download -json', text)
        self.assertIn('go mod verify', text)
        self.assertIn('GOSUMDB=sum.golang.org', text)
        self.assertIn('go1.27.5', text)
        self.assertIn('CGO_ENABLED=1', text)
        self.assertIn('apparmor seccomp netgo cgo static_build osusergo', text)
        self.assertNotIn('make static', text)
        self.assertIn('v0.35.1-rainbond.1', text)
        self.assertNotIn('vcs.modified=false', text)
        for name, source in repair.BINARIES.items():
            self.assertIn('/out/bin/' + name, text)
            self.assertIn(source[1], text)
        self.assertNotIn('/out/bin/buildctl', text)
        final = repair.final_dockerfile(recipe, 'amd64')
        self.assertIn('FROM ' + repair.BASE_IMAGE, final)
        self.assertIn('apk add --no-network --upgrade', final)
        self.assertNotIn('allow-untrusted', final)
        self.assertNotIn('buildctl', final)
        self.assertIn('sha256sum -c', final)

    def test_module_download_attestation_requires_both_real_sums(self):
        module = repair.load_recipe()['modules']['runc']
        valid = {'Path': module['path'], 'Version': module['version'], 'Sum': module['sum'],
                 'GoModSum': module['go_mod_sum']}
        self.assertTrue(repair.verify_module(valid, module))
        for key in valid:
            with self.subTest(key=key), self.assertRaises(ValueError):
                repair.verify_module({**valid, key: 'wrong'}, module)

    def test_rootfs_inventory_checks_all_unchanged_files_links_and_apk_actual_versions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            def archive(path, changed=False, tamper=False):
                with tarfile.open(path, 'w') as stream:
                    for name, data in [('usr/bin/buildctl', b'original' if not tamper else b'tampered'),
                                       ('usr/bin/buildkitd-entrypoint', b'wrapper'),
                                       ('usr/bin/buildkitd', b'new' if changed else b'old'),
                                       ('lib/apk/db/installed', b'P:busybox\nV:1.37.0-r32\n\n')]:
                        entry = tarfile.TarInfo(name); entry.size = len(data); entry.mode = 0o755
                        stream.addfile(entry, io.BytesIO(data))
                    entry = tarfile.TarInfo('bin/sh'); entry.type = tarfile.SYMTYPE; entry.linkname = '/bin/busybox';stream.addfile(entry)
            base = root / 'base.tar'; after = root / 'after.tar'; archive(base); archive(after, True)
            before = repair.rootfs_inventory(base); result = repair.rootfs_inventory(after)
            self.assertTrue(repair.verify_preserved(before, result, {'usr/bin/buildkitd', 'lib/apk/db/installed'}))
            archive(after, True, True)
            with self.assertRaisesRegex(ValueError, 'preserv|changed'):
                repair.verify_preserved(before, repair.rootfs_inventory(after), {'usr/bin/buildkitd', 'lib/apk/db/installed'})
            self.assertEqual(repair.apk_inventory('P:busybox\nV:1.37.0-r32\nA:x86_64\n\n')['busybox']['version'], '1.37.0-r32')
            with self.assertRaises(ValueError):repair.apk_inventory('P:busybox\nV:x\n\nP:busybox\nV:y\n')

    def test_elf_architecture_and_static_interpreter_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'binary';file.write_bytes(elf('amd64'))
            self.assertEqual(repair.elf_architecture(file), 'amd64')
            file.write_bytes(b'not-elf')
            with self.assertRaises(ValueError):repair.elf_architecture(file)
            data = bytearray(elf('arm64'));struct.pack_into('<Q', data, 32, 64);struct.pack_into('<H', data, 56, 1)
            data += struct.pack('<IIQQQQQQ', 3, 0, 0, 0, 0, 0, 0, 0);file.write_bytes(data)
            with self.assertRaisesRegex(ValueError, 'static|interpreter'):repair.elf_architecture(file)


class OrchestrationTests(unittest.TestCase):
    def _exercise(self, directory, tamper=None):
        recipe = repair.load_recipe(); work = Path(directory) / 'build'; calls = []
        config = 'sha256:' + 'b' * 64
        inspections = 0
        expected_target = '127.0.0.1:5000/cnb/buildkit:test'
        def buildinfo(name):
            source = repair.BINARIES[name][0]
            main_module={'buildkit':'github.com/moby/buildkit','runc':'github.com/opencontainers/runc','cni':'github.com/containernetworking/plugins'}[source]
            main_version=recipe['sources'][source]['tag']+('' if source=='cni' else '+dirty')
            lines = [name + ': go1.27.5', '\tmod\t'+main_module+'\t'+main_version, '\tbuild\tGOOS=linux', '\tbuild\tGOARCH=amd64',
                     '\tbuild\tCGO_ENABLED=' + ('1' if source == 'runc' else '0'),
                     '\tbuild\tvcs.revision=' + recipe['sources'][source]['commit'],
                     '\tbuild\tvcs.modified=' + ('false' if source == 'cni' else 'true')]
            tags = {'runc': 'apparmor,seccomp,netgo,cgo,static_build,osusergo', 'buildkit': 'osusergo,netgo,static_build,seccomp,grpcnotrace'}
            if source in tags:lines += ['\tbuild\t-tags=' + ('netgo' if tamper == 'missing-seccomp' else tags[source])]
            if source in recipe['modules']:
                module = recipe['modules'][source]
                version = 'v0.2.0' if tamper == 'old-linked-module' and source == 'buildkit' else module['version']
                lines += ['\tdep\t' + module['path'] + '\t' + version + '\t']
            return '\n'.join(lines) + '\n'
        def compiled(output):
            (output / 'bin').mkdir(); evidence = output / 'evidence';evidence.mkdir()
            for name in repair.BINARIES:
                file = output / 'bin' / name;file.write_bytes(elf('arm64' if tamper == 'wrong-elf' else 'amd64'))
                file.chmod(0o755);(evidence / (name + '-buildinfo.txt')).write_text(buildinfo(name))
            packages = ''.join('P:' + name + '\nV:' + version + '\nA:x86_64\n\n' for name, version in recipe['compiler_packages'].items())
            (evidence / 'compiler-apk-installed').write_text(packages)
            (evidence / 'compiler.txt').write_text('go version go1.27.5 linux/amd64\n')
            for name in recipe['sources']:
                (evidence / (name + '-source-tree.txt')).write_text('c' * 40)
                (evidence / (name + '-source-tag-commit.txt')).write_text(recipe['sources'][name]['commit'])
                (evidence / (name + '-patch.diff')).write_text('patched' if name != 'cni' else '')
                (evidence / (name + '-status.txt')).write_text(' M go.mod\n' if name != 'cni' else '')
                for suffix in ('modules.json', 'vendor.tar', 'go.mod', 'go.sum'):(evidence / (name + '-' + suffix)).write_text('fixture')
                if name in recipe['modules']:
                    module = recipe['modules'][name]
                    (evidence / (name + '-module.json')).write_text(json.dumps({'Path': module['path'], 'Version': module['version'], 'Sum': module['sum'], 'GoModSum': module['go_mod_sum']}))
        def export(destination, candidate):
            with tarfile.open(destination, 'w') as archive:
                files = {'usr/bin/buildctl': b'tampered' if candidate and tamper == 'original-file' else b'original-buildctl',
                         'usr/bin/buildkitd-entrypoint': b'original-wrapper'}
                files.update({'usr/bin/' + n: elf('amd64') if candidate else b'original' for n in repair.BINARIES})
                installed = ''
                for package in recipe['apks']['amd64']:
                    version = 'bad' if candidate and tamper == 'apk-version' else package['version']
                    installed += 'P:' + package['package'] + '\nV:' + version + '\nA:' + ('noarch' if package['package']=='busybox-binsh' else 'x86_64') + '\n\n'
                files['lib/apk/db/installed'] = installed.encode()
                for name, data in files.items():
                    member = tarfile.TarInfo(name);member.size = len(data);member.mode = 0o755
                    archive.addfile(member, io.BytesIO(data))
        def checked(command, **kwargs):
            nonlocal inspections
            args = [str(x) for x in command];calls.append(args)
            if args[:2] == ['crane', 'config']:return json.dumps({'architecture': 'amd64', 'os': 'linux'})
            if args[:2] == ['docker', 'cp']:compiled(Path(args[-1]));return ''
            if args[:2] == ['docker', 'create']:return 'candidate-container' if args[-1] == config else 'base-container'
            if args[:2] == ['docker', 'export']:export(Path(args[3]), args[-1] == 'candidate-container');return ''
            if args[:3] == ['docker', 'image', 'inspect']:
                inspections += 1
                return 'sha256:' + 'e' * 64 if tamper == 'tag-drift' and inspections > 1 else config
            if args[:2] == ['crane', 'digest']:return 'sha256:' + 'd' * 64
            if args[:2] == ['crane', 'manifest']:return json.dumps({'config': {'digest': 'wrong' if tamper == 'remote-image' else config}})
            return ''
        def clone(source, target, environment):target.mkdir()
        def download(url, file, expected):
            with tarfile.open(file, 'w:gz') as archive:
                meta = tarfile.TarInfo('.PKGINFO');meta.size = 0;archive.addfile(meta, io.BytesIO())
        with mock.patch.object(repair, 'native_architecture', return_value='amd64'), \
             mock.patch.object(repair, 'checked', side_effect=checked), \
             mock.patch.object(repair, '_clone', side_effect=clone), \
             mock.patch.object(repair, '_download', side_effect=download), \
             mock.patch.object(repair, '_cleanup'), \
             mock.patch.object(repair, 'verify_postinstall', side_effect=lambda a,b,before,after,*args: repair._PostinstallEffects(before,after,{})):
            try:
                result = repair.build(lock_fixture(), 'amd64', work, expected_target)
            except ValueError:
                if tamper not in ('remote-image',):
                    self.assertFalse(any(c[:2] == ['docker', 'push'] for c in calls))
                raise
        return result, calls, work

    def test_full_native_orchestration_only_pushes_explicit_verified_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            result, calls, work = self._exercise(directory)
            self.assertEqual(result['architecture'], 'amd64')
            self.assertEqual(len(result['binaries']), 6)
            self.assertTrue(result['image'].endswith('@sha256:' + 'd' * 64))
            self.assertEqual([c for c in calls if c[:2] == ['docker', 'push']],
                             [['docker', 'push', '127.0.0.1:5000/cnb/buildkit:test']])
            self.assertEqual(json.loads((work / 'auth/config.json').read_text()), {'auths': {}})
            self.assertEqual(json.loads((work / 'metadata.json').read_text()), result)
            self.assertNotIn('/src', (work / 'final/Dockerfile').read_text())

    def test_actual_output_tampering_fails_before_push_and_wrong_remote_config_fails_after_push(self):
        for tamper in ('old-linked-module', 'wrong-elf', 'original-file', 'apk-version', 'missing-seccomp', 'tag-drift', 'remote-image'):
            with self.subTest(tamper=tamper), tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
                self._exercise(directory, tamper)

    def test_public_source_clone_verifies_exact_sha_and_clean_checkout(self):
        source = repair.load_recipe()['sources']['runc']
        def checked(command, **kwargs):
            if 'rev-parse' in command:return source['commit'] + '\n'
            return ''
        with mock.patch.object(repair, 'checked', side_effect=checked) as call:
            repair._clone(source, Path('/fixture/source'), {})
            self.assertTrue(any(source['commit'] in c.args[0] for c in call.call_args_list))
        with mock.patch.object(repair, 'checked', return_value='wrong'):
            with self.assertRaises(ValueError):repair._clone(source, Path('/fixture/source'), {})

    def test_download_checksum_mismatch_and_cleanup_failures_do_not_change_evidence(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(repair.urllib.request, 'urlopen', return_value=io.BytesIO(b'actual bytes')):
            with self.assertRaises(ValueError):repair._download('https://public.test/file', Path(folder) / 'file', '0' * 64)
        with mock.patch.object(repair.subprocess, 'run', side_effect=OSError('cleanup unavailable')):
            repair._cleanup(['docker', 'rm', 'unique-owned-container'], {})


class BuildInfoDiagnosticsTests(unittest.TestCase):
    def test_identity_failure_reports_only_safe_actual_and_expected_fields(self):
        recipe=repair.load_recipe()
        info='binary: go1.27.5\n\tbuild\tGOOS=linux\n\tbuild\tGOARCH=arm64\n\tbuild\tCGO_ENABLED=0\n\tbuild\tvcs.revision='+recipe['sources']['buildkit']['commit']+'\n\tbuild\tvcs.modified=true\n\tbuild\tUNRELATED_ENV=never-print-this\n'
        with self.assertRaises(ValueError) as error:repair.verify_buildinfo(info,'buildkitd','amd64',recipe)
        text=str(error.exception)
        self.assertIn('buildkitd',text)
        self.assertIn('"GOARCH": "arm64"',text)
        self.assertIn('"GOARCH": "amd64"',text)
        self.assertIn('"go_header": "go1.27.5"',text)
        self.assertNotIn('never-print-this',text)
        self.assertNotIn('UNRELATED_ENV',text)


class CniReportIsolationTests(unittest.TestCase):
    def test_go_report_checksum_updates_are_isolated_and_requirement_changes_fail(self):
        import os
        import subprocess
        for change_requirements in (False, True):
            with self.subTest(change_requirements=change_requirements), tempfile.TemporaryDirectory() as directory:
                root=Path(directory);source=root/'source';source.mkdir();report=root/'report';report.mkdir();tools=root/'tools';tools.mkdir()
                (source/'go.mod').write_text('module fixture\n\ngo 1.24.2\n');(source/'go.sum').write_text('original sums\n')
                original_mod=(source/'go.mod').read_bytes();original_sum=(source/'go.sum').read_bytes()
                (tools/'git').write_text('#!/bin/sh\nexit 0\n');(tools/'git').chmod(0o755)
                script='#!/bin/sh\nset -eu\nfile=\nfor arg in "$@"; do case "$arg" in -modfile=*) file=${arg#-modfile=};; esac; done\n[ -n "$file" ]\nprintf "new checksum\\n" >> "${file%.mod}.sum"\n'
                if change_requirements:script+='printf "require changed v1.0.0\\n" >> "$file"\n'
                (tools/'go').write_text(script);(tools/'go').chmod(0o755)
                command='\n'.join(repair.module_report_commands('cni')).replace('/out/evidence',str(report))
                result=subprocess.run(['/bin/sh','-ec',command],cwd=source,env=dict(os.environ,PATH=str(tools)+':'+os.environ['PATH']),capture_output=True)
                self.assertEqual(result.returncode==0,not change_requirements)
                self.assertEqual((source/'go.mod').read_bytes(),original_mod)
                self.assertEqual((source/'go.sum').read_bytes(),original_sum)
                self.assertIn('new checksum',(report/'cni-report.sum').read_text())


class SignedApkBackupTests(unittest.TestCase):
    def test_exact_busybox_account_backups_require_unchanged_original_bytes_and_metadata(self):
        original={'type':'file','sha256':'a'*64,'mode':0o644,'uid':0,'gid':0}
        before={'etc/group':original,'etc/passwd':{**original,'sha256':'b'*64},'etc/shadow':{**original,'sha256':'c'*64,'mode':0o640,'gid':42}}
        after=copy.deepcopy(before)
        for name in before:after[name+'-']=copy.deepcopy(before[name])
        self.assertTrue(repair.verify_preserved(before,after,set()))
        for path, key, value in [('etc/group-','sha256','0'*64),('etc/group-','mode',0o666),
                                 ('etc/group-','type','symlink'),('etc/group-','uid',1),
                                 ('etc/group','sha256','d'*64)]:
            bad=copy.deepcopy(after);bad[path][key]=value
            with self.subTest(path=path,key=key),self.assertRaises(ValueError):repair.verify_preserved(before,bad,set())

    def test_backup_allowance_never_extends_to_other_files_or_changed_account_originals(self):
        original={'type':'file','sha256':'a'*64,'mode':0o644,'uid':0,'gid':0}
        before={'etc/group':original}
        for path in ('etc/group+', 'etc/group.bak', 'etc/gshadow-', 'etc/arbitrary-'):
            with self.subTest(path=path),self.assertRaises(ValueError):repair.verify_preserved(before,{**before,path:original},set())
        with self.assertRaises(ValueError):
            repair.verify_preserved(before,{'etc/group':{**original,'sha256':'b'*64}}, {'etc/group'})

    def test_unexpected_changes_report_all_paths_and_safe_metadata_without_contents(self):
        original={'type':'file','sha256':'a'*64,'mode':0o644,'uid':0,'gid':0}
        before={'etc/group':original};after={**before,'etc/unknown':{**original,'sha256':'b'*64},'usr/bin/buildctl':{**original,'sha256':'c'*64}}
        with self.assertRaises(ValueError) as error:repair.verify_preserved(before,after,set())
        message=str(error.exception)
        self.assertIn('etc/unknown',message);self.assertIn('usr/bin/buildctl',message)
        self.assertIn('sha256',message);self.assertIn('mode',message)


class PostinstallAccountTests(unittest.TestCase):
    def accounts(self):
        before={'etc/group':b'root:x:0:\nusers:x:100:\n','etc/passwd':b'root:x:0:0:root:/root:/bin/sh\n','etc/shadow':b'root:!:1:0:99999:7:::\n'}
        after={**before,'etc/group':before['etc/group']+b'klogd:x:101:klogd\n',
               'etc/group-':before['etc/group']+b'klogd:x:101:\n',
               'etc/passwd':before['etc/passwd']+b'klogd:x:100:101:klogd:/dev/null:/sbin/nologin\n',
               'etc/passwd-':before['etc/passwd'],'etc/shadow':before['etc/shadow']+b'klogd:!:20000:0:99999:7:::\n','etc/shadow-':before['etc/shadow']}
        return before,after

    def test_only_exact_locked_klogd_addition_and_two_stage_group_backup_are_valid(self):
        before,after=self.accounts();result=repair.verify_account_changes(before,after,20000,20000)
        self.assertEqual(result['service_account'],{'name':'klogd','uid':100,'gid':101,'home':'/dev/null','shell':'/sbin/nologin','locked':True})
        self.assertNotIn('root:',json.dumps(result));self.assertNotIn('klogd:!',json.dumps(result))
        for path,value in [('etc/group',after['etc/group'].replace(b'root:x:0:',b'root:x:1:')),
                           ('etc/group-',before['etc/group']),('etc/passwd',after['etc/passwd'].replace(b'/sbin/nologin',b'/bin/sh')),
                           ('etc/shadow',after['etc/shadow'].replace(b'klogd:!:',b'klogd::')),
                           ('etc/shadow',after['etc/shadow'].replace(b'20000',b'19990')),
                           ('etc/passwd-',b'changed')]:
            with self.subTest(path=path),self.assertRaises(ValueError):repair.verify_account_changes(before,{**after,path:value},20000,20000)

    def test_apk_log_accepts_only_six_exact_upgrade_records_and_fixed_scripts(self):
        recipe=repair.load_recipe();packages=recipe['apks']['amd64'];before={r['package']:{'version':'old-'+r['package']} for r in packages};before['apk-tools']={'version':'3.0.9-r0'}
        prior=b'original package log\n';files=' '.join('./'+r['package']+'-'+r['version']+'.apk' for r in sorted(packages,key=lambda r:r['package']))
        lines=['Running `apk add --no-network --upgrade '+files+'` at 2026-12-03 00:00:00','apk-tools 3.0.9-r0, compiled for x86_64.']
        lines += ['('+str(i)+'/6) Upgrading '+r['package']+' ('+before[r['package']]['version']+' -> '+r['version']+')' for i,r in enumerate(packages,1)]
        lines += ['Executing busybox-1.37.0-r32.post-upgrade','Executing busybox-1.37.0-r32.trigger','OK: 33.6 MiB in 59 packages']
        after=prior+('\n'.join(lines)+'\n').encode();repair.verify_apk_log(prior,after,packages,before,'x86_64',59)
        for invalid in (after+b'Executing arbitrary.post-upgrade\n',after.replace(b'33.6 MiB in 59',b'33.6 MiB in 60'),after.replace(b'Upgrading openssl',b'Installing openssl'),after.replace(b'original package log',b'modified old log')):
            with self.assertRaises(ValueError):repair.verify_apk_log(prior,invalid,packages,before,'x86_64',59)


class SignedScriptDatabaseTests(unittest.TestCase):
    def test_actual_signed_control_names_hashes_account_changes_and_log_form_one_closed_effect(self):
        import gzip
        def tar_bytes(files,compressed=True):
            stream=io.BytesIO()
            with tarfile.open(fileobj=stream,mode='w') as archive:
                for name,data in files.items():
                    member=tarfile.TarInfo(name);member.size=len(data);member.mode=0o755;archive.addfile(member,io.BytesIO(data))
            return gzip.compress(stream.getvalue(),mtime=0) if compressed else stream.getvalue()
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);packages=copy.deepcopy(repair.load_recipe()['apks']['amd64']);new_scripts={}
            for row in packages:
                controls={'.PKGINFO':('pkgname = '+row['package']+'\npkgver = '+row['version']+'\narch = '+('noarch' if row['package']=='busybox-binsh' else 'x86_64')+'\n').encode()}
                if row['package']=='busybox':controls.update({name:b'#!/bin/sh\nexit 0\n' for name in ('.post-install','.post-upgrade','.trigger')})
                signed_control=tar_bytes(controls);data=tar_bytes({'.SIGN.fixture':b'public fixture'})+signed_control+tar_bytes({'payload':b'public fixture'})
                path=root/(row['package']+'-'+row['version']+'.apk');path.write_bytes(data);row['sha256']=hashlib.sha256(data).hexdigest()
                control_sha=hashlib.sha1(signed_control).hexdigest()
                for name,body in controls.items():
                    if name!='.PKGINFO':new_scripts[row['package']+'-'+row['version']+'.X1'+control_sha+name]=body
                actual=repair._apk_scripts(path,row,'x86_64')
                self.assertEqual(actual,{name:hashlib.sha256(body).hexdigest() for name,body in new_scripts.items() if name.startswith(row['package']+'-'+row['version']+'.X1')})
            before,after=PostinstallAccountTests().accounts()
            def installed(fixed):
                return ('P:apk-tools\nV:3.0.9-r0\nA:x86_64\n\n'+''.join('P:'+r['package']+'\nV:'+(r['version'] if fixed else 'old-'+r['package'])+'\nA:'+('noarch' if r['package']=='busybox-binsh' else 'x86_64')+'\n\n' for r in packages)).encode()
            old_scripts={'unrelated-1.X1'+'f'*40+'.post-upgrade':b'unchanged script','busybox-old-busybox.X1'+'e'*40+'.post-upgrade':b'old busybox script'}
            new_scripts.update({name:data for name,data in old_scripts.items() if name.startswith('unrelated-')})
            before.update({'lib/apk/db/installed':installed(False),'lib/apk/db/scripts.tar.gz':tar_bytes(old_scripts),'var/log/apk.log':b'original log\n','etc/apk/repositories':('\n'.join(repair.AUDITED_REPOSITORIES)+'\n').encode()})
            args=' '.join('./'+r['package']+'-'+r['version']+'.apk' for r in sorted(packages,key=lambda r:r['package']))
            lines=['Running `apk add --no-network --upgrade '+args+'` at 2026-12-03 00:00:00','apk-tools 3.0.9-r0, compiled for x86_64.']
            lines+=['('+str(i)+'/6) Upgrading '+r['package']+' (old-'+r['package']+' -> '+r['version']+')' for i,r in enumerate(packages,1)]
            lines+=['Executing busybox-1.37.0-r32.post-upgrade','Executing busybox-1.37.0-r32.trigger','OK: 33.6 MiB in 7 packages']
            after.update({'lib/apk/db/installed':installed(True),'lib/apk/db/scripts.tar.gz':tar_bytes(new_scripts),'var/log/apk.log':before['var/log/apk.log']+('\n'.join(lines)+'\n').encode(),'etc/apk/repositories':before['etc/apk/repositories']})
            def write(name,files):
                path=root/name
                with tarfile.open(path,'w') as archive:
                    for n,data in files.items():
                        member=tarfile.TarInfo(n);member.size=len(data);member.mode=0o640 if n.startswith('etc/shadow') else 0o644;member.gid=42 if n.startswith('etc/shadow') else 0;archive.addfile(member,io.BytesIO(data))
                return path
            original=write('before.tar',before);candidate=write('after.tar',after)
            b=repair.rootfs_inventory(original);a=repair.rootfs_inventory(candidate)
            effect=repair.verify_postinstall(original,candidate,b,a,packages,root,'amd64',20000,20000,root)
            self.assertEqual((root/'apk-upgrade.log').read_bytes(),after['var/log/apk.log'][len(before['var/log/apk.log']):])
            self.assertTrue(repair.verify_preserved(b,a,{'lib/apk/db/installed'},effect))
            self.assertTrue(effect.public['service_account']['locked'])
            with self.assertRaises(ValueError):repair.verify_preserved(b,{**a,'unrelated':{'type':'file','sha256':'0'*64}},set(),effect)
            new_scripts['unrelated-1.X1'+'f'*40+'.post-upgrade']=b'changed script'
            after['lib/apk/db/scripts.tar.gz']=tar_bytes(new_scripts);candidate=write('after.tar',after);a=repair.rootfs_inventory(candidate)
            with self.assertRaisesRegex(ValueError,'script'):repair.verify_postinstall(original,candidate,b,a,packages,root,'amd64',20000,20000)


class ApkLogDiagnosticsTests(unittest.TestCase):
    def test_failed_log_exposes_only_bounded_public_package_metadata(self):
        packages=repair.load_recipe()['apks']['amd64']
        installed={r['package']:{'version':'old-'+r['package']} for r in packages};installed['apk-tools']={'version':'3.0.9-r0'}
        secret='not-public-credential-value'
        before=b'old private baseline must not be printed\n'
        suffix=('Running `apk add --no-network --password='+secret+' ./busybox-1.37.0-r32.apk` at 2026-12-03 00:00:00\n'
                'apk-tools 3.0.9-r0, compiled for x86_64.\n'
                '(1/6) Upgrading busybox (old-busybox -> 1.37.0-r32)\n'
                'Executing busybox-1.37.0-r32.post-upgrade\n'
                'OK: 33.6 MiB in 59 packages\nENV_SECRET='+secret+'\n')
        with self.assertRaises(ValueError) as error:repair.verify_apk_log(before,before+suffix.encode(),packages,installed,'x86_64',59)
        message=str(error.exception)
        self.assertIn('apk-tools',message);self.assertIn('3.0.9-r0',message);self.assertIn('busybox',message)
        self.assertIn('post-upgrade',message);self.assertIn('package_count',message)
        self.assertNotIn(secret,message);self.assertNotIn('ENV_SECRET',message);self.assertNotIn('old private baseline',message)
        diagnostic=repair.apk_log_diagnostic(before,before+(suffix*1000).encode(),packages,installed,'x86_64',59)
        self.assertLess(len(json.dumps(diagnostic)),16000)
        self.assertTrue(diagnostic['truncated'])


class ActualApk3LogTests(unittest.TestCase):
    def test_offline_cache_warnings_and_indented_postupgrade_match_the_actual_native_log(self):
        packages=repair.load_recipe()['apks']['amd64'];before={row['package']:{'version':'1.37.0-r31' if row['package'] in ('busybox','busybox-binsh','ssl_client') else '3.5.9-r1'} for row in packages};before['apk-tools']={'version':'3.0.9-r0'}
        arguments=' '.join('./'+row['package']+'-'+row['version']+'.apk' for row in sorted(packages,key=lambda row:row['package']))
        warnings=['WARNING: opening from cache https://dl-cdn.alpinelinux.org/alpine/v3.24/'+repo+'/x86_64/APKINDEX.tar.gz: No such file or directory' for repo in ('main','community')]
        self.assertEqual([hashlib.sha256(row.encode()).hexdigest() for row in warnings],['f443ef994cab948317d9260795d0b5799dbbb66e4a2262ad8e08b2d7ee1cf3f4','941e6f725be14ce8d17e7b042dddf8c285f2ea207bc608d0b8f864ae483871e2'])
        lines=['Running `apk add --no-network --upgrade '+arguments+'` at 2026-12-03 04:50:14','apk-tools 3.0.9-r0, compiled for x86_64.',*warnings]
        versions={row['package']:row['version'] for row in packages}
        for i,name in enumerate(('busybox','busybox-binsh','libcrypto3','libssl3','ssl_client','openssl'),1):
            lines.append('('+str(i)+'/6) Upgrading '+name+' ('+before[name]['version']+' -> '+versions[name]+')')
            if i==1:lines.append('  Executing busybox-1.37.0-r32.post-upgrade')
        lines+=['Executing busybox-1.37.0-r32.trigger','OK: 33.6 MiB in 59 packages']
        suffix=('\n'+'\n'.join(lines)+'\n').encode()
        self.assertEqual(len(suffix),942)
        self.assertEqual(hashlib.sha256(suffix).hexdigest(),'2ffa0790e41fe0d3f446268d1c3e6bd0e2d7f545189b3709f3df21e03334c211')
        result=repair.verify_apk_log(b'original\n',b'original\n'+suffix,packages,before,'x86_64',59)
        self.assertEqual(len(result['offline_cache_warnings']),2)
        for invalid in (suffix.replace(b'dl-cdn.alpinelinux.org',b'unknown.example'),suffix.replace(b'No such file or directory',b'Permission denied'),suffix+warnings[0].encode()+b'\n',suffix+b'  Executing unknown.post-upgrade\n'):
            with self.assertRaises(ValueError):repair.verify_apk_log(b'original\n',b'original\n'+invalid,packages,before,'x86_64',59)


class OfficialTagStampTests(unittest.TestCase):
    def test_clone_fetches_official_tag_and_rejects_a_different_peeled_commit(self):
        source={**repair.load_recipe()['sources']['runc'],'tag':'v1.5.2'}
        def result(command,**kwargs):
            if 'rev-parse' in command:return source['commit']+'\n'
            return ''
        with mock.patch.object(repair,'checked',side_effect=result) as command:
            repair._clone(source,Path('/fixture/source'),{})
            self.assertTrue(any('refs/tags/v1.5.2:refs/tags/v1.5.2' in call.args[0] for call in command.call_args_list))
        def wrong(command,**kwargs):
            if command[-1]=='refs/tags/v1.5.2^{commit}':return '0'*40+'\n'
            return result(command,**kwargs)
        with mock.patch.object(repair,'checked',side_effect=wrong),self.assertRaisesRegex(ValueError,'tag'):
            repair._clone(source,Path('/fixture/source'),{})

    def test_runc_release_main_module_must_be_naturally_stamped_and_remain_dirty(self):
        recipe=repair.load_recipe();recipe['sources']['runc']['tag']='v1.5.2';source=recipe['sources']['runc'];module=recipe['modules']['runc']
        info='binary: go1.27.5\n\tmod\tgithub.com/opencontainers/runc\tv0.0.0-20260924211222-29dd3dc2b13b+dirty\n'
        info+='\tdep\t'+module['path']+'\t'+module['version']+'\n'
        for name,value in {'GOOS':'linux','GOARCH':'amd64','CGO_ENABLED':'1','vcs.revision':source['commit'],'vcs.modified':'true','-tags':'apparmor,seccomp,netgo,cgo,static_build,osusergo'}.items():info+='\tbuild\t'+name+'='+value+'\n'
        with self.assertRaisesRegex(ValueError,'module|version'):repair.verify_buildinfo(info,'buildkit-runc','amd64',recipe)
        fixed=info.replace('v0.0.0-20260924211222-29dd3dc2b13b+dirty','v1.5.2+dirty')
        self.assertTrue(repair.verify_buildinfo(fixed,'buildkit-runc','amd64',recipe))
        with self.assertRaises(ValueError):repair.verify_buildinfo(fixed.replace('v1.5.2+dirty','v1.5.2'),'buildkit-runc','amd64',recipe)


if __name__ == '__main__':
    unittest.main()
