from pathlib import Path
import unittest

import yaml

ROOT=Path(__file__).resolve().parents[2]


def load(name):return yaml.safe_load((ROOT/'.github/workflows'/name).read_text())


class ReleaseProofWorkflowTests(unittest.TestCase):
    def test_native_receipts_cover_all8roles_both_architectures_including_ui(self):
        jobs=load('release-v6.yml')['jobs']
        self.assertEqual(set(jobs['rainbond-region']['strategy']['matrix']['component']),{'api','chaos','worker','mq','init-probe'})
        self.assertEqual(jobs['rainbond-region']['strategy']['matrix']['arch'],['amd64','arm64'])
        for name in ('rainbond-region','rainbond-ui','rainbond-operator','rainbond-allinone'):
            steps=jobs[name]['steps']
            build=next(s for s in steps if s.get('id')=='build')
            self.assertEqual(build['uses'],'docker/build-push-action@v6')
            self.assertEqual(build['with']['labels'],'${{ steps.native-metadata.outputs.labels }}')
            record=next(s for s in steps if s.get('id')=='native-proof')
            self.assertEqual(record['if'],"inputs.producer_context != ''")
            if name=='rainbond-allinone':
                self.assertEqual(build['if'],"inputs.producer_context == ''")
                native=next(s for s in steps if s.get('id')=='native-build')
                self.assertEqual(native['if'],"inputs.producer_context != ''")
                self.assertIn('console_native_export.py build',native['run'])
                expected="${{ inputs.producer_context != '' && steps.native-build.outputs.digest || steps.build.outputs.digest }}"
                mirror=next(s for s in steps if s.get('name')=='Save image digest for Aliyun sync')
                self.assertEqual(mirror['env']['IMAGE_DIGEST'],expected)
            else:
                expected='${{ steps.build.outputs.digest }}'
            self.assertEqual(record['env']['BUILDX_DIGEST'],expected)
            self.assertIn('release_build_proof.py record',record['run'])

    def test_legacy_defaults_and_output_value_set_are_preserved(self):
        workflow=load('release-v6.yml');events=workflow.get('on',workflow.get(True))
        self.assertEqual(events['workflow_dispatch']['inputs']['producer_context']['default'],'')
        self.assertEqual(events['workflow_call']['inputs']['producer_context']['default'],'')
        self.assertEqual(events['workflow_dispatch']['inputs']['outputs']['default'],'')
        output=next(s for s in workflow['jobs']['rainbond-unit-test']['steps']if s.get('name')=='Validate the two legacy output modes')
        self.assertIn('type=registry,oci-mediatypes=true,compression=estargz,force-compression=true',output['run'])
        self.assertIn("''|",output['run'])
        self.assertIn('exit 1',output['run'])

    def test_source_capture_is_production_resume_only_and_receipt_adds_no_approval(self):
        root=load('release.yml')['jobs']
        capture=next(s for s in root['cnb-state']['steps']if s.get('id')=='source-assets')
        self.assertEqual(capture['if'],"inputs.continuation_id != '' && inputs.mode == 'production'")
        self.assertEqual(capture['env']['CONTINUATION_ID'],'${{ inputs.continuation_id }}')
        self.assertEqual(root['go']['environment'],'release-go')
        job=load('release-v6.yml')['jobs']['producer-receipt']
        self.assertNotIn('environment',job)
        self.assertNotIn('secrets.',str(job))
        self.assertIn("inputs.producer_context != ''",job['if'])
        self.assertIn('multi-arch-manifest',job['needs'])

    def test_original_context_and_producer_ref_flow_automatically_without_request_json(self):
        root=load('release.yml')['jobs']
        self.assertEqual(root['build']['with']['producer_context'],'${{ needs.gate.outputs.producer_context_ap }}')
        go=next(s for s in root['go']['steps']if s.get('name')=='Publish release and start downstream')
        self.assertEqual(go['env']['PRODUCER_REF_AP'],'${{ needs.build.outputs.producer_ref_ap }}')
        self.assertIn('-f producer_ref_ap="$PRODUCER_REF_AP"',go['run'])
        self.assertNotIn('request_json',go['run'])
        publish=load('release-publish.yml');events=publish.get('on',publish.get(True))
        self.assertEqual(events['workflow_dispatch']['inputs']['producer_ref_ap']['default'],'')
        fetch=next(s for s in publish['jobs']['prepare']['steps']if 'release_build_proof.py fetch'in s.get('run',''))
        self.assertEqual(fetch['if'],"inputs.producer_ref_ap != ''")
        self.assertEqual(publish['jobs']['publish']['environment'],'release-publish')

    def test_C_preparation_and_consumption_precede_both_formal_publications_without_manual_source_JSON(self):
        jobs=load('release-publish.yml')['jobs']
        prepare=jobs['offline-inputs']
        self.assertEqual(prepare['needs'],'offline-preflight')
        self.assertEqual(prepare['if'],"inputs.producer_ref_ap != ''")
        step=next(s for s in prepare['steps']if s.get('id')=='prepared')
        self.assertIn('offline_auto.py',step['run'])
        self.assertIn('--sources "$RUNNER_TEMP/offline-source-inputs/source.json"',step['run'])
        self.assertNotIn('offline-source-preparation.json',str(jobs))
        self.assertNotIn('request_json',step['run'])
        continuation=jobs['offline-continuation']
        self.assertEqual(continuation['uses'],'./.github/workflows/cnb-offline-continuation.yml')
        self.assertEqual(continuation['with']['request_json'],'${{ needs.offline-inputs.outputs.request_json }}')
        self.assertIn("inputs.producer_ref_ap == ''",jobs['roi']['if'])
        first=jobs['release-after-offline']
        self.assertEqual(first['environment'],'release-go')
        self.assertIn('offline-continuation',first['needs'])
        self.assertIn("inputs.mode == 'production'",first['if'])
        self.assertEqual(jobs['prepare']['needs'],'release-after-offline')
        self.assertEqual(jobs['publish']['environment'],'release-publish')
        self.assertIn("inputs.mode != 'test'",jobs['notify-failure']['if'])

    def test_original_strict_producer_does_not_wait_for_C_or_publish_a_formal_release(self):
        jobs=load('release.yml')['jobs']
        handoff=jobs['offline-handoff']
        self.assertNotIn('environment',handoff)
        self.assertEqual(handoff['needs'],['gate','build','images'])
        self.assertNotIn('needs.upgrade-acceptance.result',handoff['if'])
        body='\n'.join(s.get('run','')for s in handoff['steps'])
        self.assertIn('release_handoff.py',body)
        self.assertNotIn('gh release',body)
        self.assertIn("inputs.continuation_id == ''",jobs['draft']['if'])
        self.assertIn("inputs.mode == 'production'",jobs['go']['if'])


if __name__=='__main__':unittest.main()
