#!/usr/bin/env python3
"""Supplemental authentic negative-test inputs; never a negative-test result.

The original assets.py schema stays unchanged. Missing signed packages or a
reviewed different-image bridge and recovery source remain pending.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import sys

import assets

c = assets.c
COMPONENTS = {'rbd-api': 'rbd-api', 'rbd-worker': 'rbd-worker',
              'rbd-chaos': 'rbd-chaos', 'rbd-mq': 'rbd-mq', 'rbd-app-ui': 'rainbond'}


def pending(expected, architecture):
    c.require(architecture in c.ARCHES)
    return {'schema_version': 1, 'kind': 'rainbond-offline-negative-inputs', **expected,
            'architecture': architecture, 'closure_only': True,
            'complete': False, 'platform_deployed': False,
            'wrong_architecture': {'status': 'pending', 'complete': False,
                'reasons': ['original signed platform package declaring only the other architecture is required']},
            'genuine_bridge': {'status': 'pending', 'complete': False,
                'reasons': ['reviewed distinct-image normal producer, signed platform and compatible bridge are required']},
            'backup_restore': {'status': 'pending', 'complete': False,
                'reasons': ['measured pre-upgrade backup, compatibility and verified restoration are required']}}


def verify_wrong_architecture(row, architecture, work, reader, expected, proof, trust):
    """Verify a real signer-produced variant; never mutate an existing archive."""
    c.require(architecture in c.ARCHES)
    other = 'arm64' if architecture == 'amd64' else 'amd64'
    receipt = assets.signed_job(row, reader)
    c.require(receipt.get('bundle_kind') == 'platform'
              and receipt.get('version') == expected['version']
              and row['producer']['source_sha'] == expected['source_commits']['rainbond'],
              'wrong-architecture signer must use the reviewed current candidate source')
    publishers = os.environ.get('OFFLINE_ACCEPTANCE_PLATFORM_PUBLISHER_WORKFLOWS',
                                row['producer']['workflow_path']).split(',')
    c.require(receipt.get('publisher_workflow_path') in publishers,
              'unapproved platform publishing workflow')
    source = assets.read_json(reader, row['source_receipt_ref'])
    for field, value in (('release', expected['version']),
                         ('online_manifest_sha256', expected['cnb_manifest_sha256']),
                         ('lock_sha256', expected['lock_sha256'])):
        c.require(source.get(field) == value and receipt.get('source', {}).get(field) == value,
                  'wrong-architecture package uses another original candidate source')
    archive = assets.download_binary(row['archive_ref'], Path(work) / ('platform-only-' + other + '.tar'), reader)
    manifest, _ = assets.inspect_package(archive, 'platform', other,
        manifest_sha256=receipt['archive']['bundle_manifest_sha256'])
    c.require(manifest.get('version') == receipt.get('version')
              and manifest.get('key_id') == receipt.get('key_id') and manifest['key_id'] in trust,
              'wrong-architecture package must retain the provisioned signer identity')
    c.require(manifest.get('architectures') == [other]
              and set(manifest.get('components', {})) == set(COMPONENTS),
              'negative package must declare exactly the other architecture and five platform components')
    for component, role in COMPONENTS.items():
        image = manifest['components'][component]
        original = proof['images'][role]
        c.require(image.get('architectures') == [other]
                  and image.get('reference') in (original['image'], original['children'][other]),
                  'negative component must use the exact candidate index or other-architecture child')
    return {'archive': str(archive), 'archive_ref': row['archive_ref'], 'manifest': manifest,
            'architecture': other, 'producer': row['producer'], 'job_id': row['job_id'],
            'source_receipt_ref': row['source_receipt_ref'], 'archive_receipt_ref': row['archive_receipt_ref'],
            'signature_verification_required': True, 'closure_only': True, 'platform_deployed': False}


def verify(args, *, reader=None):
    """Consume a separately uploaded typed association after original closure."""
    work = Path(args.output).absolute()
    c.require(not work.exists() and not any(p.is_symlink() for p in (work, *work.parents)))
    work.mkdir(mode=0o700, parents=True)
    stage = 'original-candidate'
    try:
        sys.path.insert(0, str(assets.ROOT.parent / 'upgrade-validation'))
        import acceptance_receipt
        reader = reader or assets.offline_inputs.Resolver(work / 'metadata', os.environ)
        _, proof, expected = acceptance_receipt.load_candidate(args.producer_ref_ap, reader)
        result = pending(expected, args.architecture)
        stage = 'supplemental-association'
        value = assets.decode(assets.regular(args.inputs).read_bytes())
        c.exact(value, {'schema_version', *expected.keys(), 'public_trust_ref', 'wrong_architecture'})
        c.require(value['schema_version'] == 1)
        for key, item in expected.items():
            c.require(value.get(key) == item, 'negative inputs use another original producer: ' + key)
        rows = value['wrong_architecture']
        c.require(isinstance(rows, dict) and set(rows) <= set(c.ARCHES))
        row = rows.get(args.architecture)
        if row is not None:
            stage = 'provisioned-public-trust'
            reference = value['public_trust_ref']
            c.require(c.digest(os.environ.get('OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'))
                      and reference['sha256'] == os.environ['OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256'],
                      'negative package cannot authorize its own trust')
            trust = assets.read_json(reader, reference)
            c.require(trust and all(isinstance(k, str) and len(base64.b64decode(v, validate=True)) == 32
                                    for k, v in trust.items()))
            stage = 'original-other-architecture-package'
            material = verify_wrong_architecture(row, args.architecture, work, reader, expected, proof, trust)
            result['wrong_architecture'] = {'status': 'materialized', 'complete': True, 'materialized': material}
        # Even a complete wrong-architecture input is not an executed rejection,
        # and cannot stand in for an absent different-image bridge or restoration.
        result['original_inputs'] = value
        (work / 'negative-assets.json').write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
        return result
    except Exception:
        (work / 'failure.json').write_text(json.dumps({'complete': False, 'closure_only': True,
            'platform_deployed': False, 'stage': stage}) + '\n')
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['verify'])
    for field in ('producer-ref-ap', 'inputs', 'output'):
        parser.add_argument('--' + field, required=True)
    parser.add_argument('--architecture', choices=c.ARCHES, required=True)
    verify(parser.parse_args())


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('Negative acceptance inputs incomplete; inspect bounded failure.json.', file=sys.stderr)
        raise SystemExit(1) from None
