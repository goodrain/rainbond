# Release acceptance

Execute platform acceptance only in the official native main-dispatch workflow
`.github/workflows/release-613-acceptance.yml`. Developer machines, emulated
architectures and customer clusters are rejected. These tools publish no release
or feed.

The follow-up source connects two independent scenarios and database/spec
restoration. **The combined candidate has not completed real native platform
acceptance.** Source/unit tests, asset closure, local components and kernel-only
smokes cannot authorize release. The foundational PR2818 checkpoint and the
separate PR2819 baseline module do not by themselves contain this follow-up.

```sh
python3 hack/upgrade-validation/release_acceptance.py run \
  --version v6.13.0-release \
  --producer-ref-ap "$PRODUCER_REF_AP" \
  --offline-set-ref-ap "$OFFLINE_SET_REF_AP" \
  --acceptance-inputs-ref-ap "$ACCEPTANCE_INPUTS_REF_AP" \
  --baseline-sourcebuild-ref-ap "$BASELINE_SOURCEBUILD_REF_AP" \
  --negative-inputs-ref-ap "$NEGATIVE_INPUTS_REF_AP" \
  --architecture "$ARCHITECTURE" --output "$RUNNER_TEMP/release-acceptance"
```

## Original inputs and isolated execution

The producer ref identifies the original completed native16 release candidate.
Offline metadata accepts the existing GitHub artifact or fixed buildpack HTTPS
immutable typed ref to `continuation-result.json`. Original jobs, production
metadata, CNB locks and provenance are checked. First metadata reads use the
canonical bounded artifact-member reader, including metadata beside large
archives. The existing native consumer verifies/materializes bytes; its
tool-only receipt does not prove deployment.

`hack/offline-acceptance-assets/assets.py verify` supplies the official 6.12 cold
folder, signed environments A/B, four-role platform upgrade package and real
internal dependency fixtures. The association's `bootstrap_blueprint_ref`
materializes as `bootstrap_blueprint` and `bootstrap_blueprint_sha256`. This
protected static wrapper binds the original producer/Chart/entrypoints and
reviewed PVC/trust/Helm policy; it contains no future instance UID. It is never
passed directly to Helm as a values file. Public trust must also match the
protected `OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256` runner setting.

The full run requires `--baseline-sourcebuild-ref-ap` before installation. Its
completed producer profile binds the official b75 Core BuildKit v0.12.0 default,
native OCI bytes, a separately approved application base and the tracked
[Dockerfile template](fixtures/controlled-612.Dockerfile.in). SDK inventory is
inapplicable to this Dockerfile strategy. Source archives are uploaded first;
actual upload IDs then bind a complete profile in separate small metadata. No
current-run self-wait, future artifact ID, current environment A or installation
image inventory can substitute for these materials. The supplemental negative
ref supplies the original signed other-architecture package; missing required
negative evidence cannot be replaced by a fixture.

The current instance also runs two read-only or input-rejected online API cases:
a healthy worker must not complete a different, original 6.12 target; an empty
upgrade request must return HTTP 400 without changing CR or Pod fingerprints.
Both are mandatory in the original runtime's `online_negative_required_cases`
map. Offline negative success cannot replace them. Precise PATCH Forbidden
coverage remains a unit-layer result, and UI transport 502 coverage remains a
browser-layer result; neither is reported as native RBAC fault injection.

Authenticated metadata, five pinned private helpers and tools are prepared
outside the platform. Each scenario gets its own privileged/systemd container,
dedicated writable workspace and hash-checked read-only source/input files.
Outer authentication/command files, whole outer temp directories and Docker
sockets are not mounted. Complete tracked Git bytes are checked before launch
and in the child; rewrites, credentials and extra execution files are rejected.
Private helper implementation, sessions and SQL backups are not public outputs.

The outer workflow explicitly prepares the cached native base using
`ACCEPTANCE_CONTAINER_BASE_IMAGE`, `ACCEPTANCE_CONTAINER_TOOL_LOCK` and
`ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256`. The lock is
[fixtures/native-tools-lock.json](fixtures/native-tools-lock.json). There is no
implicit pull fallback. Ubuntu snapshot/packages and official Helm hashes are
fixed, APT still verifies archive signatures, and no user cache is deleted to
satisfy resource checks.

## Two independent platform scenarios

`run_prepared_runtime` executes `current-candidate`, then
`controlled-official612`, in separate pristine instances. Actual container,
cluster and Rainbond-namespace UIDs must differ. Each scope must complete its
own checks with a genuine zero child exit status and matching candidate,
architecture and workflow bindings. Neither scope fills another's missing work.

The current scope installs the production ROI folder while disconnected/cold,
configures offline capability, imports A/B without implicit activation and
checks explicit activation plus persistent snapshot/bootstrap identity across
API/Chaos restarts. Supported language fixtures use real internal
npm/pip/Go/Maven/NuGet/Composer sources and actual build, push, fresh Pod pull and
HTTP checks; PHP is AMD64-only. Original queued/in-flight request identities,
SDK/cache selection, PVC watermarks, recovery faults and application-Pod network
probes are observed. Same-version capability configuration does not count as
`upgrade_passed` or `rollback_passed`.

CNB activation controls Builder/Run and language assets. Dockerfile/VM BuildKit
uses the effective explicit platform override or fixed Core default separately
from a snapshot's packaged BuildKit asset. Real Dockerfile builds and actual
BuildKit Pod image IDs verify that choice. A/B activation must preserve an
explicit global override; it does not claim Dockerfile/VM BuildKit hot-switching
or a new Dockerfile/VM environment-freezing model.

The controlled 6.12 scope has no published ports or external writers and only
the harness actor. Real old Dockerfile work records original
accepted event/service/build-version identities, source Git/recipe, actual
BuildJob/Pod images, push/pull, HTTP and a PVC watermark. Known accepted work
must complete in old consumers; actual old handler observations and the sealed
ledger close that finite window. It never peeks/dequeues MQ, claims unknown old
queues are empty, or claims old messages gained new snapshot/freeze semantics.

Only canonical API, Chaos, Worker and Console targets enter the old upgrade API
request. Publishers omit MQ before signing; consumers never edit a signed
manifest. MQ CR/spec, Deployment template and actual Pod/container/image/start/
restart identities must remain unchanged through migration, new business under
the old broker, capability configuration and restoration. Full new installation
still includes candidate MQ; the retained broker is not a fifth upgraded role.

The current scope retains its namespace-confined fence and CNI-priority checks.
Legacy uses inspected Docker internal networking, no ports, blackhole DNS, no
proxy and distinct namespaces plus ordinary read-only application-Pod probes;
its basis is `docker_internal+readonly_pod_probes`, without an additional legacy
iptables fence. Both need real Pod IPv4/IPv6/DNS public rejection and working
internal DNS/HTTP. Host curl alone cannot prove platform isolation.

## Shared two-phase capability and measured restoration

`prepare_capability_inputs` validates the original blueprint bytes and creates
only the reviewed named PVC and public-trust ConfigMap, then reads actual state.
WaitForFirstConsumer Pending is valid preparation and is never called ready.
After the real API consumer exists, readiness requires Bound/PV identity and
topology, retained trust data, the candidate API controller chain/native image,
effective public offline configuration and a real writable configured-root
mount. No synthetic consumer bypasses WFFC.

The host's `derive_retained_mq_values` receives the complete validated wrapper,
actual original Helm values and live MQ/Operator/component observations. Derived
phase values and sensitive raw spec/render inputs stay private. With genuine
upgrade semantics (`helm template --is-upgrade` and server dry-run in the same
release/context), `configure_retained_capability` independently checks actual
raw renders. Phase one applies only the Operator Deployment with Recreate and
no rollingUpdate. Old Operator Pods must exit and the new native image/retention
configuration must take effect while MQ and four accepted targets stay intact.
Only then does phase two render, server-dry-run and apply full Helm. Missing
original Helm ownership, MQ drift, wrong targets or unsafe renders fail closed;
install rendering, resource adoption or a handwritten queue count cannot bypass
these checks.

`restore_journey.capture_restore_point` takes private observed backups before
migration. Database slots come from actual API flags/container environment,
not an ROI `database_mode` label: region defaults to MySQL, Console to SQLite,
and supported configured slots follow their observed type. MySQL must resolve
to the verified local database Pod; SQLite files require actual storage binding.
Unknown/external bindings fail closed. Results report actual
`databases[].slot/type`; a mixed MySQL/SQLite platform is not SQLite-only.

`restore_and_verify` requires an observed different-image migration, blocks
harness writes, stops four service writers/Operator, restores original database
schema/data and four component specs/images, then checks original service/PVC
watermark, HTTP, Registry data and unchanged MQ. Its scope is
`controlled-four-components-and-databases`, with
`helm_release_metadata_restored=false`. It does not rewrite Helm release
metadata or count a same-image restart or failed path guard as rollback.

The combined candidate must include the separately owned schema/blueprint
reader (`3fe68bbd`, PR2822), bounded artifact reader (`e135dcdf`) and reviewed
host implementation (owner source checkpoint `9bc08aca`, pending DCO delivery).
Their files are integrated by their owners, not copied into this acceptance
change. Real producer inputs and native execution remain mandatory afterwards.

## Original evidence and immutable artifact sequence

`scenario_composition.write_combined` checks each unique original scope result,
actual exit and candidate bindings before writing the sole formal
`evidence/runtime-result.json`. A green returned header cannot override failed
original JSON. Exact public bytes and hashes survive in bounded carriers;
fixtures and private/unlisted files are rejected.

1. A successful `run` writes `child-draft.json`, `package-set.json` and bounded
   `evidence/*.json`. Upload only those metadata files as the evidence artifact.
2. Seal against the actual original upload, then upload `child.json` separately:

   ```sh
   python3 hack/upgrade-validation/acceptance_receipt.py seal \
     --producer-ref-ap "$PRODUCER_REF_AP" --directory "$DIRECTORY" \
     --artifact-id "$ARTIFACT_ID" --artifact-name "$ARTIFACT_NAME" \
     --output "$SEALED_DIRECTORY/child.json"
   ```

3. `bind --directory DIR --artifact-id ID --artifact-name NAME --output-ref REF`
   compares local/original uploaded bytes and creates the child typed ref.
   `--file` defaults to `child.json`; use `aggregate.json` after aggregation.
4. `assemble --producer-ref-ap AP --parts parts.json --output aggregate.json`
   requires `{amd64: typedRef, arm64: typedRef}` and both native jobs successful;
   its own aggregate job may still be in progress.
5. Upload and bind the aggregate independently. Formal publication checks the
   entire successful parent run and aggregate job afterwards.

`seal` and `assemble` require the original runtime kind and every required
measured check true. Database-only evidence, asset closure, a tool smoke or
diagnostic JSON cannot replace deployment. Same run/attempt, five repository
SHAs, producer file hash, CNB manifest/lock, registry refs and original
entrypoints hash remain bound. This child's disconnected ROI install and the
producer's public `install.sh` smoke are distinct, mandatory evidence; neither
substitutes for the other. No synthetic producer ref is generated.

The independent MySQL migration runner is documented in
[migrations/README.md](migrations/README.md). Its auxiliary receipts remain
`database_only=true` and `platform_deployed=false`.
