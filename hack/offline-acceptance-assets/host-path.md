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
