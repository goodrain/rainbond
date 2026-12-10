# Executing the original offline installation and package API

`host_path.py` is an acceptance helper for an isolated native Linux host. It
runs the existing ROI/Helm installers and existing Region API. It does not
implement an upgrade coordinator, alter trust, download missing data, or emit a
passed deployment receipt. The runtime owner must collect real Pod imageID,
Console/API health, data preservation, and build→push→pull→HTTP results.

## Transfer and cold installation

Materialize the existing production `offline_set` through its normal consumer.
Transfer the entire resulting folder, including `offline-packages/`, to the
matching native host. Also materialize the independently locked official 6.12
folder. `SHA256SUMS` must be externally bound by the producer descriptor; computing
an ad hoc sum of a modified folder is not provenance. The helper verifies exact
file closure, complete hashes, and rejects links before running ROI.

```sh
python3 hack/offline-acceptance-assets/host_path.py install \
  --folder "$OFFICIAL_612_FOLDER" --architecture "$ARCHITECTURE" \
  --cluster-config "$PRIVATE_CLUSTER_CONFIG" \
  --sums-sha256 "$OFFICIAL_612_SUMS_SHA256"
```

This executes `./roi up -f "$PRIVATE_CLUSTER_CONFIG" --mode offline` with the
verified folder as the working directory. The matching ROI producer and SDK
selection determine the complete RKE2/Calico/Operator/system image and optional
storage/MySQL inventory, including the full candidate MQ. An ordinary signed
platform upgrade updates only the four declared non-MQ components; it cannot
replace the complete RKE2 installation resources.
Root is required by ROI. Host packages, kernel prerequisites and disk capacity
remain checked by ROI's normal prepare stage; nothing is installed via a public
package-manager fallback here. Sensitive cluster configuration stays outside
source control and acceptance evidence.

## First capability transition from pristine official 6.12

Official 6.12 has no `/v2/cluster/offline` package API. A signed package therefore
cannot be submitted directly to that binary. First enable the reviewed baseline
capability using the existing installation method. This is a separate bridge;
record its image replacements as the actual 6.12 migration. After replacing
those images, applying a signed package with identical images demonstrates
signature/transport/idempotence only. It is not evidence that a signed package
performed the first 6.12 migration.

The acceptance runtime must first stop new source-build admission through its
existing isolated-environment maintenance control. Drain both running builds
(including clone/discovery stages) and the legacy queued requests. Keep that
control active through baseline installation. Old requests lack a frozen
snapshot, so the helper must not guess their environment or leave them queued
for the new consumer.

The measured bridge input has this shape (values are observations, not manually
filled assertions):

```json
{
  "schema_version": 1,
  "kind": "rainbond-legacy-build-drain",
  "cluster_uid": "observed-kube-system-namespace-uid",
  "observed_at": 0,
  "new_builds_blocked": true,
  "active_build_count": 0,
  "legacy_queued_request_count": 0,
  "measurement_refs": {
    "admission": {"path": "<raw-admission-file>", "sha256": "<sha256>", "size": 1},
    "inflight": {"path": "<raw-builder-phases-file>", "sha256": "<sha256>", "size": 1},
    "queue": {"path": "<raw-exact-queue-file>", "sha256": "<sha256>", "size": 1}
  }
}
```

The helper reads and hashes all three raw files, checks their matching cluster UID
and <=60 second observation timestamps, and requires the named observed sources:

- Admission: kind `rainbond-legacy-admission-observation`, source
  `isolated-runtime-admission-gate/v1`, `new_builds_blocked=true`.
- Inflight: kind `rainbond-legacy-inflight-observation`, source
  `isolated-runtime-builder-phases/v1`, and exact phase counts
  `{ "clone": 0, "discover": 0, "build": 0 }`.
- Queue: kind `rainbond-legacy-queue-observation`, a reviewed read-only source,
  exact `queue_key`, `readonly=true`, `key_matches_enqueue_pop=true`, `count=0`.

All raw files also carry `schema_version=1`, `cluster_uid` and `observed_at`.
Manual declarations and `metric_size`/`mq_size_metric` observations are rejected.
The current MQ metric queries a different key from enqueue/pop. No supported
exact read-only probe has been reviewed yet, so
`SUPPORTED_LEGACY_QUEUE_SOURCES` is empty and the bridge intentionally blocks
until that probe is implemented and its concrete source/schema is reviewed.
Tests patch only a test-only probe source to exercise the gate; they do not make
an unsupported production observation valid. Preserve the actual raw measurement
bytes in the final native evidence artifact. The independent runtime owns the
real admission control and queue/build observations.

Import the exact candidate's platform/Operator/system images through the existing
ROI offline preparation path before invoking Helm. The reviewed candidate local
Chart must be the original `release-entrypoints` artifact, externally bound by the
acceptance root to the candidate producer and actual feed image configuration.
Do not regenerate a chart or installation script from a new checkout. Its bytes
must correspond to the same five source SHAs and render image identities
contained in that full inventory. Use the installed release's original values
and a separately reviewed candidate overlay. The overlay enables
`offlineUpgrade.enabled`, supplies appropriate durable storage and the immutable
runner image, and sets `Cluster.installVersion` to the reviewed baseline.
`Cluster.rainbondImageRepository` must match the preloaded images. If required
CRDs change, apply the candidate's reviewed CRD procedure first; Helm upgrade
does not automatically update existing CRDs.

```sh
python3 hack/offline-acceptance-assets/host_path.py bootstrap-capability \
  --chart "$CANDIDATE_FOLDER/offline-packages/rainbond.tgz" \
  --chart-sha256 "$CANDIDATE_CHART_SHA256" \
  --original-values "$PRIVATE_ORIGINAL_HELM_VALUES" \
  --original-values-sha256 "$ORIGINAL_VALUES_SHA256" \
  --candidate-values "$REVIEWED_CANDIDATE_VALUES" \
  --candidate-values-sha256 "$CANDIDATE_VALUES_SHA256" \
  --drain-evidence "$MEASURED_LEGACY_DRAIN_JSON" \
  --drain-evidence-sha256 "$LEGACY_DRAIN_SHA256" \
  --kubeconfig "$PRIVATE_KUBECONFIG"
```

The fixed command is `helm upgrade rainbond <local-chart> --namespace rbd-system
--kubeconfig <private-file> --values <original> --values <candidate> --wait
--timeout 30m`. The helper does not print installer output or configuration,
install a missing Helm release, reuse arbitrary defaults, generate signing
identity, or change the registry. Missing historical resources, required CRD
procedure, trusted public verification material, or reviewed bridge/candidate
values blocks this sequence. A successful Helm exit still needs real component,
database and business checks.

## Signed platform package and separate environment import/activation

Install the existing publisher public trust through the normal administrator
configuration process. Signing remains in the existing protected publishing
identity; the helper never accepts private signing material.

The API base is the direct Region endpoint `/v2/cluster/offline`. Supply its
existing authorization header via `OFFLINE_ACCEPTANCE_AUTHORIZATION` in the
protected process environment. The helper accepts HTTPS using normal CA
validation, or a loopback HTTP `kubectl port-forward` endpoint. It disables
proxy inheritance and redirects, and does not print responses or credentials.

```sh
python3 hack/offline-acceptance-assets/host_path.py package \
  --api-base "$REGION_OFFLINE_API" \
  --file "$SIGNED_PLATFORM_ARCHIVE" --sha256 "$PLATFORM_ARCHIVE_SHA256" \
  --action platform

python3 hack/offline-acceptance-assets/host_path.py package \
  --api-base "$REGION_OFFLINE_API" \
  --file "$SIGNED_ENVIRONMENT_A_ARCHIVE" --sha256 "$ENVIRONMENT_A_SHA256" \
  --action import

python3 hack/offline-acceptance-assets/host_path.py activate \
  --api-base "$REGION_OFFLINE_API" --environment-id "$IMPORTED_A_SNAPSHOT_ID"
```

The package command creates/resumes an upload, sends chunks with `Upload-Offset`,
completes parsing, waits for `ready`, obtains a passing plan, and starts an
idempotent operation. `--package-id` resumes only a server package whose original
name/size/hash match the local archive. It never upgrades an unsigned preview.
HTTP 202 means wait. Polling requires the same operation/package/action and a
terminal `succeeded`; unknown states, failure, changed identities, timeouts and
connection loss fail closed.

Environment import does not activate. Run the separate `activate` entry only
after the runtime has verified that import left the old active environment and
frozen requests unchanged. `--runtime-usage` supplies the existing API's observed
runtime-usage JSON when required; this helper does not invent component language
constraints. Repeat with signed environment B, assert genuinely different
runtime output, and measure preservation of queued/running/retried snapshot IDs.
No package import receipt alone proves those properties.

Python integration entry points are `install`, `bootstrap_capability`, `Client`,
`upload`, `execute`, `activate`, and `wait_operation`. The independent runtime
passes `on_accepted` to `execute`/`activate` to persist safe operation/package/action IDs before polling. It can then reattach `wait_operation` (or the `wait` CLI) after self-update
or a disconnected client; it must not mark a request completed on connection
loss. All returned helper summaries remain `ready=false` and
`platform_deployed=false` pending those independent real deployment checks.

## Two controlled scopes that retain the original MQ

The Python helpers `derive_retained_mq_values` and
`configure_retained_capability` support `legacy-official612` and
`current-candidate`. The latter configures a freshly installed candidate at the
same version. It consumes its own actual installation context, never the old
ledger. Neither path turns a same-image configuration into signed upgrade,
rollback, readiness or business success. The generic `validate_legacy_drain`
and its empty supported queue-source list remain unchanged.

The static `blueprint` argument is the **complete dictionary** returned by
`bootstrap_blueprint.validate`: header, original Chart/entrypoint refs, namespace,
release, PVC/trust policy and `values`. It is not a Helm values dictionary or a
JSON path. The canonical producer/consumer schema is defined only in
`bootstrap_blueprint.py`. The original blueprint byte SHA is supplied separately
and must equal `expected.bootstrap_blueprint_sha256`. The wrapper header is
revalidated against `expected.platform_proof` and protected
`expected.public_trust_sha256`; no future instance UID belongs in that artifact.

```python
first = derive_retained_mq_values(
    blueprint, original_helm_values, actual_live_capture, 1, scope=scope)
second = derive_retained_mq_values(
    blueprint, original_helm_values, actual_live_capture, 2, scope=scope)
result = configure_retained_capability(
    chart, chart_sha256, original_values_path, original_values_sha256,
    blueprint=blueprint, blueprint_sha256=original_blueprint_sha256,
    phase1_values=private_first_path, phase1_values_sha256=first_raw_sha256,
    phase2_values=private_second_path, phase2_values_sha256=second_raw_sha256,
    kubeconfig=private_kubeconfig, expected=expected,
    observation_reader=read_original_local_bytes, observe=observe,
    runner=fixed_privileged_runner, scope=scope,
    journey=legacy_journey if scope == 'legacy-official612' else None,
    current=current_context if scope == 'current-candidate' else None)
```

`bootstrap_retained_612_capability` is a keyword-compatible legacy adapter to
this shared function. The runtime owns actual PVC/trust provisioning and
post-configuration Bound/mount/runner/business checks. WFFC Pending is preparation,
not readiness. This helper does not duplicate that storage implementation.

Live capture contains the separate kube-system `cluster_uid` and rbd-system
`rbd_system_uid`, namespace/release, raw MQ component/Deployment/Service/Pods,
four actual component CRs, and actual operator resources. See
`retained-mq-interface.fixture.json` for exact callback shape and symbolic inputs.
The original broker container image string comes from its actual Deployment;
the raw component spec may legitimately omit image or contain another alias.
The deriver preserves absent fields, unknown fields, null, false and zero.
Numbers outside the lossless Helm range (absolute value >=2^53) are rejected.
Existing Helm ownership must already match all three fields; the helper never
adopts a resource or inserts missing ownership.

Phase 1 preserves the actual installed Cluster version and all four accepted
image pins. It runs the original Chart with `helm template --is-upgrade
--show-only templates/deployment.yaml`. It independently parses the actual
render and requires exactly one operator Deployment, one replica, Recreate,
explicit `rollingUpdate: null`, the approved immutable operator image, and the
exact eight-key `MQ_RETENTION_CONFIG` identity. It server-dry-runs and applies
only this one resource. The admitted dry-run resource is parsed and checked too.
The pinned Chart computes the wire spec hash using Helm/Go JSON encoding;
the Python MQ snapshot hash is a different convention.

Phase 2 cannot start until all original operator Pod UIDs are absent and the
actual new Ready operator Pod uses the candidate native graph, correct retention
environment, observed Deployment generation, and controlling ReplicaSet chain.
Every observation also compares the original MQ process fingerprint and raw
spec/template/ownership/replicas. Phase 2 renders the complete overlay with
`--is-upgrade`, then performs an actual `helm upgrade --dry-run=server
--output=json`. Both original manifests are parsed; they must agree and preserve
the exact MQ CR spec/ownership and all four accepted image refs. Only then is
the same private input applied by Helm. Post-apply observations repeat the
operator and MQ checks.

All reopened inputs are snapshotted to an independent private 0700 directory
with 0400 files, removed on success or failure. Original values, raw renders,
kubeconfig, raw specs and command output stay private. Parser, observer, reader
and runner errors redact private contents. Public results contain input/render
hashes and transport status; `ready`, `platform_deployed`, `upgrade_passed`,
`rollback_passed` and `signed_upgrade_passed` remain false.

The trusted callback is
`observe(stage, *, dry_run_release=None)`. Stages are exactly
`before-phase1`, `after-phase1`, `before-phase2`, `after-phase2`.
Each result has schema 1, kind `rainbond-retained-mq-host-observation`, scope,
stage, actual Unix-second observation time, both namespace UIDs, `live`, a
**direct** canonical `mq_retention.capture` snapshot in `mq`, and the complete
actual `operator_pods` list (including terminating Pods). Legacy additionally
includes unchanged `admission` facts. The observation must be <=60 seconds old.
The helper lazily uses the acceptance owner's fixed-path MQ verifier.

### Bounded official 6.12 ledger

The legacy validator accepts only
`kind=rainbond-official612-retained-mq-journey`,
`scope=disposable-official612-owned-workload`, schema 1, binding, raw refs,
`baseline_sourcebuild_ref`, `sealed_at_ms`, and three explicit false claims:
`unknown_queues_observed`, `legacy_mq_empty_claimed`,
`old_messages_new_freeze_claimed`. This is a finite harness maintenance boundary,
not a queue-empty assertion or a guarantee about unknown old messages.

Bindings include actual acceptance/candidate producer identities, architecture,
both namespace UIDs, candidate Core SHA, full actual actor
`rbacc<run>a<attempt>-<12hex-nonce>`, original producer/CNB/lock/entrypoint/
baseline-install/baseline-sourcebuild hashes. Root's expected values and the
actual main-run environment must match. Driver ownership uses actual
container/network IDs, internal network, no published ports, sole actor, and
distinct inner/outer namespace IDs.

The source-build receipt is the independently verified official 6.12 Dockerfile
profile: exact BuildKit v0.12.0 plus reviewed app-base native graphs, SDK null,
original recipe and OCI archive provenance. Root verifies original jobs, all
bytes and OCI closure. Profile metadata is independently uploaded after archive
IDs exist; the profile need not share an artifact with the archives. The old
platform-only installation lock does not substitute for this input.

Each rooted original observation ref is `{path,sha256,size}`, <=4 MiB; aliases,
links, reader substitution and mismatched bytes are rejected. Common envelope:
`schema_version=1`, `kind=rainbond-retained-612-<key>`,
`source=trusted-disposable-runtime/v1`, original binding SHA, observed_at, facts.
Keys are ownership, admission, accepted_work, completed_work, mq_before.

Accepted work uses `requests` with exact six fields event_id, service_id,
build_version, request_kind, source_commit, submitted_at_ms. Completion matches
the identity triple and original commit/time, actual_deploy_version, success,
finish time, actual build/app Pod identities, HTTP marker hash and roles_used.
Actual old Jobs and old consumer imageIDs close the same finite inventory.
Admission proves the harness writer gate, terminal user actions, no active
known handlers/Jobs, and complete IDs. Admission and accepted-work facts retain
the same actual Node writer gate sealed_at_ms, equal to the journey seal. Both
raw envelopes may be captured later. Mutating actions finish before the seal;
closed read-only polls may finish later, before their actual capture. Ledger
timestamps do not expire during a rollout; operations precede the transition.

Every used role includes an original rooted evidence_ref, exact source native/
config digests and basis. A real BuildKit executor Pod/container/imageID and
matching Job UID are mandatory; metadata-only roles cannot stand in for actual
execution. An app-base role binds both the original public-FROM recipe and actual
internal-alias-FROM source bytes, recomputed from the pinned candidate template.
The internal alias retains the original native manifest. It never invents an
app-base Pod. These source checks never manufacture observed IDs.
