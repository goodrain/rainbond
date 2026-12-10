# Signed offline CNB environment delivery

The completed CNB continuation remains the authority for current image graphs,
SDK byte coverage, anonymous public download checks, and both native consumers.
`cnb-offline-bundle.yml` converts that exact completed production result into the
standard `build-environment` archive accepted by the offline update page.

## Release gate contract

Call the reusable `.github/workflows/cnb-offline-bundle.yml` after
`cnb-offline-continuation.yml` has completed successfully. Supply:

- `result_ref`: the immutable HTTPS `result_ref` returned by continuation finalization,
  encoded with the existing `offline_wire` format.
- `release`: the exact target, for example `v6.13.0-release`.
- `online_sha256` and `lock_sha256`: the original accepted current online descriptor
  and lock hashes from that release gate. Do not substitute the offline projection hash.
- `job_name`: the exact current run job display name, including a reusable caller
  prefix (for example `<caller-job> / signed-offline-bundle`).
- `producer_workflow_path`: the actual top-level caller workflow path; it must
  match the live run, and consumers must approve it in their controlled allowlist.
- `key_id`: the already provisioned trusted publisher identifier.
- `platform_range`: the explicitly validated compatible platform range.
- `offline_signing_key_base64`: protected, provisioned Ed25519 material as a reusable
  workflow secret. The workflow never generates publisher keys. Provision the public
  verification key separately in the receiving cluster's `rbd-offline-trust` ConfigMap.

The job uses the existing `cnb-release` environment, has only read permissions,
and does not publish a Release or change defaults. Its outputs are `bundle_ref`,
`source_receipt_ref`, `archive_receipt_ref`, `archive_sha256`, and `archive_size`.
The three refs identify flat files in the same immutable artifact. `bundle_ref` is an `offline_wire` encoded
`github_artifact` reference containing repository, run, attempt, artifact ID/name,
file, SHA256, and exact byte size. The referenced file is `cnb-environment.tar`.

A caller must wait for the producer job to succeed, bind it to the current source
SHA/attempt, and download the named immutable artifact before making release assets
public. Validate the binary reference with
`continuation_contract.validate_ref(reference, max_bytes=40*1024**3)`; the default
8 MiB metadata ceiling is intentionally unsuitable for the archive. Keep the bundle,
`source-receipt.json`, and `archive-receipt.json` with the final release evidence.
GitHub artifacts expire after seven days: the formal release gate must copy the exact
bytes into durable release storage. A stored artifact alone is not a public release.

## What is checked

Preparation revalidates the final result, original online identity, immutable lock,
all five image roles (Builder, Run, PHP Builder, PHP Run, BuildKit), production input
mode, both native receipts, their actual attempt-specific successful jobs, and the
original platform producer. It downloads every byte of all three current package
records without credentials, verifies full SHA256 and sizes, validates each SDK's
original file inventory and coverage of current raw dependencies, and safely extracts
and verifies the complete OCI graph. Current OCI 1.1 artifact/image manifests and
annotated attestations retain their original content. The legacy OCI release-candidate
artifact manifest media type is explicitly blocked because the registry transport
cannot preserve it; no graph members are silently removed. It keeps the original SDK archive bytes and the
exact projected CNB descriptor; it does not relabel old archives or rebuild indexes.

The payload contains `cnb-release.json`, its checksum, `images/` with the complete
original blobs/indexes, and both original dependency archives under `packages/`.
The signed manifest takes language versions from the verified descriptor. The Go
publisher signs the complete payload inventory and re-inspects the final archive.
The protected signing file stays outside the payload and is removed in a `finally`
block. No private material is included in receipts, artifact references, or logs.

The initial disk gate reserves twice the combined compressed input sizes plus
1 GiB. Extraction checks free space before each member, and a final gate reserves
space for the complete signed output. Archives exceeding the receiver's 40 GiB
upload ceiling are rejected. A failed preparation removes its owned partial output;
an existing destination is never overwritten. The workflow frees only unused SDKs
on disposable GitHub-hosted runners. Insufficient capacity remains an explicit failure.

## Local controlled publisher

After obtaining a completed production result and current gate hashes:

```sh
python3 hack/cnb-release/offline_bundle.py prepare \
  --result-ref "$CNB_COMPLETED_RESULT_REF" \
  --release v6.13.0-release \
  --online-sha256 "$CNB_ONLINE_SHA256" --lock-sha256 "$CNB_LOCK_SHA256" \
  --key-id "$OFFLINE_PUBLISHER_KEY_ID" --platform-range '>=6.13.0 <6.14.0' \
  --work-dir ./prepared-cnb

go run ./cmd/offline-package \
  -source ./prepared-cnb/payload -manifest ./prepared-cnb/bundle-config.json \
  -key "$OFFLINE_SIGNING_KEY_FILE" -output ./cnb-environment.tar
```

The existing API/chaos/operator baseline and trusted public key must already be
installed before the page can consume a standard bundle. Import verifies resources;
activation is a separate action. Retained queued/running builds keep their frozen
environment. Package-production checks do not prove a disconnected installation or
self-upgrade; those require the separate real-cluster acceptance and recovery run.

## Receipt identity

`archive-receipt.json` uses schema version 1 and kind
`rainbond-signed-offline-bundle-receipt`. Its `archive` object records the file,
SHA256, size, payload file count and `bundle_manifest_sha256`: the SHA256 of the
original `bundle.json` bytes from the archive, with no Python reserialization.
It binds `source_receipt_sha256`, original release/online/lock/offline-CNB/result
hashes in `source`, actual live `producer` repository/run/attempt/source SHA/caller
workflow path, and actual `job_id`/`job_name`. `publisher_workflow_path` separately
identifies this reusable signing workflow. It records successful package signing,
Go self-inspection and public input downloads, while `platform_deployed` and
`producer_final_success_verified` remain false. A producer cannot certify its own
future job success; consumers must independently require that exact job to finish
successfully and enforce their preconfigured caller workflow/public-trust anchors.

This workflow produces a signed CNB build environment. It does not manufacture a
signed platform GUI bundle, a complete installation folder, a historical 6.12
baseline or a second independently verified environment. Those require their own
real producer inputs and typed provenance; missing inputs remain explicit blockers.
