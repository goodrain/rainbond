# Offline acceptance assets

These producer helpers complete the inputs to the existing offline installation
and package APIs. They do not introduce a package format, change the runtime, or
authorize a release. The normal production `offline_set` remains the installation
authority. Its historical `test-bundle.json` filename/kind is preserved;
`input_contract_mode=production` and `test_only=false` distinguish production.

The [ROI contract](roi-contract.md) lists the complete cold installation tree,
including RKE2, Operator, system images and the complete candidate MQ image.
An ordinary four-component signed platform update retains the existing MQ and
cannot bootstrap a new cluster. The separate advertised k3s installation
path needs separate installation evidence.

## Producer and consumer interface

The normal release's existing encoded `producer_ref_ap` identifies the completed
native16/five-source producer. The existing `offline_set_ref_ap` identifies its
completed production continuation result. Both remain original typed refs;
GitHub metadata includes repository/run/attempt/artifact/name/file/full hash/size.
No download probe, mutable tag, or copied success field replaces these bindings.

After the original producers have succeeded, prepare a `materials.json` containing
the following fields. Each `_ref` is an existing `continuation_contract` typed ref.
No field below may be empty or refer to a different candidate:

| Field | Original producer input |
| --- | --- |
| `baseline_lock_ref` | Exact bytes of reviewed `baseline-6.12.json` in this source |
| `public_trust_ref` | Public key ID to base64 public key JSON from existing protected configuration |
| `bootstrap_values_ref` | Reviewed minimal JSON Helm overlay, with an explicitly provisioned existing PVC and exact candidate API runner image |
| `platform` | Signed ordinary four-component platform upgrade archive producer row; MQ is omitted |
| `environment_a` | Signed current CNB environment producer row |
| `environment_b` | Signed distinct CNB environment producer row |
| `fixtures` | Internal dependency archive producer row and `inventory_ref` |

Every archive row contains `archive_ref`, `producer` (existing workflow identity),
and original successful `job_id`. Signed rows also require co-artifact
`source_receipt_ref` and `archive_receipt_ref`; the latter uses the owner's
`rainbond-signed-offline-bundle-receipt` schema1: nested `archive` includes
file/hash/size/files/original `bundle.json` SHA256; producer/job/source-receipt
hash and original CNB/lock hashes remain explicit. Signed, signature-verified
and public-download flags must be true, with platform-deployed false. Environment rows additionally
contain `online_manifest_ref`, `lock_ref`, `continuation_result_ref` and
`runtime_probe: {language,command,expected}`. The environment producer invokes the
existing protected `.github/workflows/cnb-offline-bundle.yml`. Binary refs use
the receiver's **40 GiB** limit; the 8 MiB metadata ceiling remains unchanged.

The protected runner must supply `OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256`, the
SHA256 of the already provisioned public trust JSON. Uploaded metadata cannot
authorize its own publisher. `OFFLINE_ACCEPTANCE_SIGNING_WORKFLOWS` can name the
reviewed top-level signing caller workflow paths as a comma-separated allowlist;
without that configuration all signing callers are rejected. GitHub records the
caller as `run.path` for a reusable workflow; the reusable filename alone is
insufficient. A platform signing producer must
be wired by its workflow owner before use. These values contain no private keys.
This code does not read Git credentials or generate any publishing identity.

```sh
python3 hack/offline-acceptance-assets/assets.py associate \
  --producer-ref-ap "$PRODUCER_REF_AP" --offline-set-ref-ap "$OFFLINE_SET_REF_AP" \
  --materials ./materials.json --output ./acceptance-inputs.json

python3 hack/offline-acceptance-assets/assets.py verify \
  --producer-ref-ap "$PRODUCER_REF_AP" --offline-set-ref-ap "$OFFLINE_SET_REF_AP" \
  --inputs ./acceptance-inputs.json --architecture "$ARCHITECTURE" \
  --current-folder "$ORIGINAL_VERIFIED_ROI_FOLDER" --output ./assets
```

`associate` binds all five source SHAs, producer, registry index/child/config
evidence, original manifest and lock hashes through the independent acceptance
loader. It does not report the inputs as complete. Upload its exact JSON bytes
using the normal workflow artifact publisher and pass that typed ref to
`release_acceptance.py run --acceptance-inputs-ref-ap ...`. Workflow integration
belongs to the release/offline owners; these helpers do not dispatch workflows.
The combined source must include the acceptance and offline owners' modules
(`acceptance_receipt`, `release_acceptance`, `offline_bundle`, schema2 online
verification) before the full CLI can execute. Missing modules fail closed.

`verify` rechecks the original release and continuation, streams whole binary
downloads, checks original successful signing jobs and archive receipts, and
compares any supplied folder with the original immutable bootstrap metadata.
It reuses `offline_bundle.accepted` and normal candidate validation for both
environments, then compares the complete signed CNB inventory with that exact
completed descriptor. A is the release candidate. B must use different locked
Builder/Run images and language inventory, with a fixed actual runtime probe
whose expected version belongs to the inventory. Renaming a package does not
produce B. The CNB owner supplies both real candidates and their SDK/image graph.

The output `assets/assets.json` contains all original candidate bindings and:

- `complete=true`, `closure_only=true`, `database_only=false`,
  `platform_deployed=false`, `signature_verification_required=true`;
- `materialized.current_folder`, `baseline_folder`, `platform`, `public_trust`;
- `materialized.candidate_values` and `candidate_values_sha256`;
- `materialized.environment_a`/`environment_b`, including archive, original refs,
  image/language inventory, runtime probe and public trust path;
- `materialized.fixture_root` and per-ecosystem `mirror_sources` relative paths.

This is input closure only. The existing Go receiving API **must** verify package
signatures and compatibility before import/execute. The helper checks whole
archive inventory without maintaining another cryptographic verifier. Every
incomplete path writes bounded `failure.json`; no deployment success is emitted.

Ordinary platform upgrade components come from the single release policy at
`hack/release/release.py::UPGRADE_COMPONENTS`, loaded from its fixed source path
under a private module name. The policy must explicitly contain exactly
`rbd-api`, `rbd-worker`, `rbd-chaos` and `rbd-app-ui`; an older five-role policy
fails closed. Before signing, the controlled platform producer must construct
both `components` and `required_components` with those four entries and exact
`proof.images[role].image` primary references. It then packages the original OCI
digest closure and generates fresh files, archive, signature and receipts.
This verifier never deletes MQ from an already signed manifest or substitutes
feed mirror aliases. There is no automatic platform publisher implied here.
Complete ROI/Chart/normal producer inventories, native jobs, and CNB image roles
keep their original full scope, including the candidate MQ in new installations.
The native upgrade runtime separately proves the original broker process and
workload identities remain unchanged; an unchanged image alone cannot prove it.

The bootstrap overlay is a partial values document. It contains exactly
`Cluster.installVersion` and `offlineUpgrade.{enabled,existingClaim,runnerImage}`.
The claim must be explicitly provisioned by the controlled native runtime and
bound/usable before Helm; no storage class or registry is guessed. The runner
image must be the normal producer's exact API digest. The runtime first captures
`helm get values` as JSON with its full hash, then passes those original values
followed by this reviewed overlay to `bootstrap_capability`. All other custom
values remain from the original install. The original entrypoints artifact
provides the candidate Chart/feed and any required existing CRD procedure;
neither this overlay nor the offline folder replaces that entrypoint provenance.

## Internal dependency producer

[Fixtures and cold builds](fixtures/README.md) use actual authored packages and
fresh per-build caches. Before disconnecting, capture the pinned Maven plugin
graph using a clean producer repository, then create a deterministic artifact:

```sh
python3 hack/offline-acceptance-assets/fixture_server.py prepare --output ./dependencies
python3 hack/offline-acceptance-assets/fixture_server.py hydrate-maven --root ./dependencies
python3 hack/offline-acceptance-assets/assets.py pack-fixtures \
  --root ./dependencies --output ./fixtures.tar.gz
```

Upload `fixtures.tar.gz` and `dependencies/fixture-lock.json` through the existing
normal producer. Retain the exact source SHA, original job identity, full archive
hash/size and inventory typed ref in the association. No dependency is fetched
from public sources during the disconnected build. The server has no proxy
fallback. The native runtime enforces network isolation and measures requests;
the local cold-build receipt explicitly does not claim egress isolation.

## Executing and interpreting the tests

[Host/API execution](host-path.md) provides native ROI install, the existing Helm
baseline transition, chunked signed package upload, import and separate activation.
The official 6.12 transition requires measured maintenance/new-build blocking and
zero running/old queued requests. It is recorded separately from A/B freezing
once the new protocol exists. Applying identical signed images after Helm proves
transport/idempotence, not a different-image signed first upgrade.

```sh
python3 -m unittest discover -s hack/offline-acceptance-assets -p '*_test.py'
```

Local tests exercise real npm/pip/Go/NuGet dependency resolution, compilation and
HTTP marker output when those tools are installed. Maven/Composer tool absence
is not a successful language acceptance. No local result establishes platform
installation, signed self-upgrade, native ARM/AMD cluster acceptance or a release.
Unresolved historical provenance or current signing/candidate inputs remain
explicit blockers in the checked-in baseline lock and coordinator status.
