"""Bind local PHP application scans to immutable images and private cleanup."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import php_smoke_scan as scan

ID = 'sha256:' + 'a' * 64
IMAGE = 'cnb-php-app:test'
SCANNER = 'docker.io/aquasec/trivy:0.77.0@sha256:' + 'c' * 64


class BridgeTests(unittest.TestCase):
    def exercise(self, folder, failure=None):
        calls = [];inspections = 0
        process = mock.Mock();process.poll.return_value=None
        def popen(command, **kwargs):
            self.assertEqual(command, ['registry', '-port=0'])
            kwargs['stdout'].write('serving on port 12345\n');kwargs['stdout'].flush()
            return process
        def checked(command, **kwargs):
            nonlocal inspections
            args=[str(x) for x in command];calls.append(args)
            if args[:3] == ['docker', 'image', 'inspect']:
                inspections += 1
                digest='sha256:'+'b'*64 if failure=='tag-drift' and inspections>1 else ID
                return json.dumps([{'Id':digest,'Architecture':'amd64','Os':'linux'}])
            if args[:2] == ['crane', 'digest']:return 'sha256:' + 'd'*64
            if args[:2] == ['crane', 'manifest']:return json.dumps({'config':{'digest':'wrong' if failure=='remote-config' else ID}})
            return ''
        result={'blocking':[{'finding':{'Severity':'HIGH'}}] if failure=='blocker' else [],'raw_report':{}}
        target=Path(folder)/'scan'
        with mock.patch.object(scan,'native_architecture',return_value='amd64'),mock.patch.object(scan,'checked',side_effect=checked),mock.patch.object(scan.subprocess,'Popen',side_effect=popen),mock.patch.object(scan,'_ready'),mock.patch.object(scan.php_header_vex,'scan_image',side_effect=RuntimeError('scan failed') if failure=='scanner' else None,return_value=result) as scanner,mock.patch.object(scan,'_remove_tag') as remove:
            try:actual=scan.scan_application(SCANNER,IMAGE,'amd64',target)
            finally:
                process.terminate.assert_called_once();remove.assert_called_once()
                self.assertFalse((target/'.runtime').exists())
            self.assertEqual(scanner.call_args.args[1], '127.0.0.1:12345/cnb/php@sha256:'+'d'*64)
            self.assertTrue(scanner.call_args.kwargs['allow_derived'])
            self.assertIn(['docker','tag',ID,'127.0.0.1:12345/cnb/php:app'],calls)
            self.assertEqual([c for c in calls if c[:2]==['docker','push']], [['docker','push','127.0.0.1:12345/cnb/php:app']])
            self.assertEqual(actual['blocking'],result['blocking'])
        return actual

    def test_local_application_is_pushed_by_id_then_scanned_as_derived_digest(self):
        with tempfile.TemporaryDirectory() as folder:self.exercise(folder)

    def test_source_tag_drift_or_wrong_registry_config_cannot_reach_classification(self):
        for failure in ('tag-drift','remote-config'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as folder,self.assertRaises(ValueError):self.exercise(folder,failure)

    def test_failed_scanner_cleans_registry_tag_and_auth_and_blockers_stay_blocking(self):
        with tempfile.TemporaryDirectory() as folder,self.assertRaisesRegex(RuntimeError,'scan failed'):self.exercise(folder,'scanner')
        with tempfile.TemporaryDirectory() as folder:self.exercise(folder,'blocker')

    def test_native_architecture_and_validated_input_precede_external_mutations(self):
        with tempfile.TemporaryDirectory() as folder,mock.patch.object(scan,'native_architecture',return_value='amd64'),mock.patch.object(scan,'checked') as checked,mock.patch.object(scan.subprocess,'Popen') as process:
            for scanner,image,arch in [(SCANNER,IMAGE,'arm64'),('trivy:latest',IMAGE,'amd64'),(SCANNER,'--unsafe','amd64')]:
                with self.assertRaises(ValueError):scan.scan_application(scanner,image,arch,Path(folder)/'not-created')
            checked.assert_not_called();process.assert_not_called()
            self.assertFalse((Path(folder)/'not-created').exists())


    def test_native_host_and_readiness_are_strictly_loopback_without_redirects(self):
        with mock.patch.object(scan.platform,'system',return_value='Linux'),mock.patch.object(scan.platform,'machine',return_value='aarch64'):
            self.assertEqual(scan.native_architecture(),'arm64')
        with mock.patch.object(scan.platform,'system',return_value='Darwin'),self.assertRaises(ValueError):scan.native_architecture()
        response=mock.MagicMock();response.__enter__.return_value=SimpleNamespace(status=200)
        opener=mock.Mock();opener.open.return_value=response
        with mock.patch.object(scan.urllib.request,'build_opener',return_value=opener):
            scan._ready('127.0.0.1:12345')
            opener.open.assert_called_once_with('http://127.0.0.1:12345/v2/',timeout=10)
            response.__enter__.return_value.status=503
            with self.assertRaises(ValueError):scan._ready('127.0.0.1:12345')
        with self.assertRaises(ValueError):scan._NoRedirect().redirect_request(None,None,302,'redirect',{},'http://outside.test/')

    def test_cleanup_reaps_stuck_or_already_exited_registry_and_cli_blocks(self):
        process=mock.Mock();process.wait.side_effect=[scan.subprocess.TimeoutExpired('registry',5),0]
        scan._stop_registry(process);process.kill.assert_called_once()
        process=mock.Mock();process.terminate.side_effect=ProcessLookupError('already exited')
        scan._stop_registry(process)
        args=['php_smoke_scan.py','--scanner','s','--image','i','--architecture','amd64','--output-dir','out']
        with mock.patch('sys.argv',args),mock.patch.object(scan,'scan_application',return_value={'blocking':[{}]}):
            with self.assertRaises(SystemExit) as result:scan.main()
            self.assertEqual(result.exception.code,1)


if __name__=='__main__':unittest.main()
