# CNB release preparation

Run **prepare-cnb-release** with the same `vX.Y.Z-release` that will be passed to
**release**. This is a pre-E2E stage, not a third platform publication approval.

1. Resolve the latest stable upstream buildpacks, matching Noble build/run base,
   PHP Builder and its own run image, lifecycle, BuildKit, Go tools and scanner. Fix the
   four Goodrain fork commits in `lock.json`.
   Only Trivy's public GitHub latest-release lookup is anonymous, because its
   organization IP policy rejects the Actions installation token. Other GitHub
   API lookups retain authentication. HTTP errors or exhausted anonymous quota
   fail preparation; they never trigger an authentication fallback, scanner skip
   or version downgrade. Stable-release validation and scanner digest pinning remain required.
2. Rebuild the custom pnpm buildpacks and Node.js composite without replacing
   Rainbond's pnpm/Nginx order. The pnpm fallback stays on the policy's major
   line; its exact distribution and integrity are pinned and mirrored. The
   pnpm-install fork owns the configuration contract: `[metadata.default-versions]`
   declares `pnpm`, and one `[[metadata.dependencies]]` PNPM record declares the
   exact version, official npm tarball URI, SHA512 checksum and Linux amd64/arm64
   targets. Preparation updates only these two TOML blocks; it never patches Go
   source or runs source-rewriting gofmt. A fork missing this contract is rejected.
   The completed Builder inventory must contain that same PNPM artifact/provider
   on both architectures; no dependency is manually invented in the manifest.
3. Create the dual architecture Builder. Read its actual buildpack metadata and
   PHP Builder metadata; derive the six supported language lists from the
   active dependency graphs and their actual supported architectures. PHP uses
   the upstream Jammy Full builder and currently supports **amd64 only**; Java,
   Node.js, Python, Go and .NET use Noble on amd64 and arm64. The manifest records
   both image and language architecture support; no PHP arm64 image is invented.
4. Verify upstream SHA256/SHA512, mirror resources to TOS, and package dependencies
   for amd64/arm64 plus **one full multi-architecture OCI image archive**. Mirror
   layout preserves the paths expected by `BP_DEPENDENCY_MIRROR`.
5. Scan each image only on architectures it actually supports for all
   HIGH/CRITICAL vulnerabilities, including findings without a published fix. Build/run each supported language and Node
   package manager on its native runner. On arm64, PHP is explicitly skipped
   with its unsupported reason in the job summary, never recorded as tested. Scan
   every finished application image as well, covering runtime JDK/Node/Nginx
   dependencies absent from the Builder's own filesystem.
6. Generate Region's shared language/image catalog and Console image defaults;
   open one PR per repository. The platform PR explicitly lists added/removed
   language versions. Merge both PRs, run the existing full prerelease E2E, and
   then supply the exact candidate to the formal release gate. Preparation runs
   the target-version verifier against both source checkouts before uploading
   readiness or opening PRs. Both existing publication approvals remain required.
7. Online readiness does not certify an offline archive. Offline production must
   consume the same original manifest/lock, role indexes and dependency catalog,
   produce its own verified archives, and pass the separate offline contract.
   Installers must verify immutable package identities rather than infer a
   version from a mutable storage directory.

All compute uses standard GitHub-hosted `ubuntu-24.04` and `ubuntu-24.04-arm`
runners. Images, each dependency architecture, the complete OCI archive, and
native smoke verification run in separate jobs. Dependencies are verified,
uploaded, archived and deleted one at a time. Small compressed JSON records pass
through job outputs; large packages go directly to TOS, avoiding Actions artifact
storage quotas. Only public PHP scan JSON and its exact applicability evidence
use a small Actions artifact retained for three days. No self-hosted machine or
paid larger runner is required.

The locked crane client writes the complete OCI layout without converting
Docker manifest lists into OCI indexes. Every original manifest digest, native
image config, attestation and reachable blob remains intact. Archive generation
checks every blob's SHA256 and size, retains the original import names, and
streams deterministic gzip/tar output while deleting consumed temporary blobs.
The archive client uses a dedicated Docker configuration; credential values are
removed from its child environment.

BuildKit resolution selects the latest official stable release within the
explicit range `>=0.35.1, <1.0.0`. A new 0.x minor still has to pass both native
engine and strict scan gates; an unknown 1.x requires compatibility review. The
audited 0.35.1 image has an explicit source/module/APK repair recipe. Its native
jobs rebuild real executables and upgrade signed fixed APKs before authenticating
to the candidate registry. They preserve the other upstream image files and
record source commits, full module/vendor/patch hashes, compiler, ELF architecture,
and actual installed package versions. An absent repair marker cannot make that
known vulnerable upstream digest acceptable. The final two-child index is checked
against each actual native image config.

Both Dockerfile and VM worker Pods use the same daemonless command helper. It
selects the upstream cgroup entrypoint when available while preserving explicit
`BUILDKITD` and image overrides. Acceptance runs actual `RUN`, push, cold local and
registry cache reuse, VM uncompressed output, and a privileged Pod with the worker's
real command/mount/argument contract on native amd64 and arm64 Kind 1.30.4 nodes.
The node image digest, observed kubelet/runtime/kernel/cgroup, selected BuildKit
digest and fixed worker source hashes bind each proof. This exercises the current
Kubernetes 1.30/containerd 1.7 baseline on the hosted kernel/cgroup-v2 environment;
it does not claim execution coverage of older customer kernels or cgroup-v1 nodes.
The official runc requirements remain compatible with the installer's Linux 4.15
minimum; this change does not upgrade the host Kubernetes, kernel or containerd.

PHP's audited `linux-libc-dev` findings concern kernel implementation code absent
from its userspace-header package. The checked-in assessment enumerates exact
image child digests, architectures, package PURLs/versions, 668 CVE IDs and primary
file/CNA evidence hashes. A copied or rebuilt image must be exported again and
match the audited package and every header-file fingerprint before inheritance.
The raw Trivy JSON and original severities remain intact, with separate explicit
`not_affected` / `vulnerable_code_not_present` dispositions and OpenVEX output.
New CVEs, changed headers, other packages and actual Go/ar findings remain blocking.
This is an image-component assessment, with no conclusion about the host kernel.

Noble's audited buildpack releases have their own exact source repair recipe.
Both native jobs rebuild the 32 affected executable targets in their original OCI
layers, preserving buildpack IDs, versions, order and dependency metadata. Each
role must pass its upstream unit tests, reachable-vulnerability check and strict
image scan before registry authentication. Preparation verifies each real native
config and combines exactly those two child manifests; readiness rehashes the
saved index bytes and checks both native digests again. Noble's Ubuntu 24.04
`linux-libc-dev` assessment is separate from PHP's Jammy assessment: it covers only
its 353 enumerated CVEs and exact native package/header fingerprints. A derived
Builder must export and verify those bytes again; other packages and new findings
remain blocking.

Retries reuse the candidate branch's lock. Set `refresh=true` only to explicitly
check upstream again. Before a candidate PR exists, use **Re-run failed jobs** or
provide that preparation's `lock_run_id` in a new run; its fixed lock is restored
from the completed workflow log. Each build attempt gets a fresh image tag; uploaded package
and readiness URLs contain their content hashes. Existing objects are read back
and compared, never deliberately overwritten. Configure immutable tags and a
deny-overwrite/versioned policy on the snapshot storage prefix as defense against
concurrent or out-of-band writers.

`policy.json` declares default language lines and pnpm's major version. An upstream
update that drops the current default fails preparation and requires an explicit
policy decision. It cannot silently turn a JDK 13 selection into JDK 15. Removed
versions disappear from new-build choices; an explicitly unsupported request is
rejected. Target architecture is checked before construction: requesting PHP
on arm64 produces an explicit unsupported-architecture error, including when a
custom Builder override has no verified matching inventory. The language catalog
remains global; this adds no architecture database or new management API.
Supporting an end-of-life language and providing a security fix are
separate decisions: a new Builder cannot manufacture an upstream security patch.

The 6.13 policy keeps the generated .NET default at **10.0**, with 10.0 as
its explicitly eligible default, and selects **Go 1.26**. An unavailable .NET
10.0 fails preparation until its replacement is reviewed. The newly built
inventory remains authoritative for exact versions and architecture support.
The preceding 6.12 catalog included Node 18/20; those lines are absent from the
current upstream-derived catalog and are not restored as unverified EOL choices.
A project constraint requiring an unavailable line fails its next build. An old
saved selection may fall back only to a verified, visible, administrator-allowed
current default that still satisfies the project constraint. PHP currently
supports amd64 only; use a supported architecture or a Dockerfile/other build
strategy. A custom Builder whose digest lacks a matching verified inventory has
capability **unknown** and cannot inherit the official Builder's default proof.

Updating a platform affects subsequent builds. Existing application images and
running containers receive runtime security fixes only after rebuilding and
deploying the applications. This pipeline does not restart customer workloads.
The offline packages cover the CNB environment and its declared dependencies;
application npm/Maven/Gradle/pip/Go/NuGet dependencies require separately configured
internal mirrors. They are not automatically crawled from customer source code.

## Manual release-intent preparation

An ordinary preparation produces candidate evidence and PRs. To prepare the
original intent required by the formal gate, explicitly set
`release_intent=true`, `mode=production` and the release `notes` on
`prepare-cnb-release`. This still performs preparation only. Configure all three
reviewed repository variables first:
`REVIEWED_ROI_SOURCE_SHA`, `REVIEWED_E2E_HEAD_SHA`, `REVIEWED_E2E_PR`.
The SHA values are exact reviewed commits; the E2E PR must be merged with that
reviewed head before the observer accepts its workflow source. Missing pins fail
before a journal is written. Dispatch inputs cannot replace those pins.

```sh
gh workflow run prepare-cnb-release.yml --repo goodrain/rainbond --ref main \
  -f version=v6.13.0-release -f delivery=online -f refresh=true \
  -f release_intent=true -f mode=production -f notes='<reviewed release notes>'
```

Use `refresh=true` only for the first preparation before the intent has a pinned
lock. A retry restores that original lock and must use `refresh=false`; another
run's `lock_run_id` cannot replace it. An already finalized intent is resumed
through the continuation rather than rebuilt. The reusable output
`release_intent_id_ap` encodes its 64 hexadecimal digits as A-P digits; decode it
before using it as `continuation_id`. Manual runs also show the original intent
ID in their job summary.

After both generated PRs are reviewed and merged, manually run
`cnb-release-continuation.yml`. Its existing `scan` dispatches the fixed private
full E2E workflow. A later scan validates and persists the original E2E result,
including restoration, before dispatching the candidate release workflow with
the same intent ID, mode and notes. Missing evidence or moved reviewed sources
remain blocking. Final publication retains its separate approvals and acceptance
contract; starting preparation never records a successful E2E or publishes a
release.

## Candidate identity and consumer contract

The normal workflow remains restricted to the repository default branch. Merge
reviewed preparation-source changes before resolving a fresh candidate; any
change to a locked preparer or worker source requires a new resolve and native
build. A failed upstream request, scan or native build fails preparation. Never
edit a lock hash, relabel an old `dev-cnb` image or clear a recovery marker to
promote a test result.

```sh
python3 hack/cnb-release/release.py check-lock \
  --lock hack/cnb-release/lock.json --release v6.13.0-release
python3 hack/cnb-release/release.py verify \
  --release v6.13.0-release --delivery online --console ../rainbond-console
```

Both commands use the exact checked-out preparation sources. For a new online
candidate, manifest schema 1 contains `online_readiness` schema 2 with
`purpose=release_candidate`, `test_only=false`, the original `lock_sha256`, and
one `build_id` shared by all five role images. Capture validates each public
index, native child/config and full dependency bytes. Readiness reaches
`native_verified` only after both native BuildKit proofs and all selectable
language/package-manager build, run and strict scan receipts pass. Legacy schema
1 `test_only=true` evidence retains its test meaning and cannot pass the normal
release verifier. An online candidate still has no offline packages.

Consumers use the original `cnb-release.json`, `.sha256` and `lock.json` bytes.
The manifest supplies `images`, `image_architectures`,
`online_readiness.images[*].children` (manifest/config digests), `languages`,
`language_architectures`, `package_managers`, `artifacts` (SDK URLs, checksums,
provider and architecture), and `dependency_mirror` as one inventory. Core's
`util/constants/cnb_release_generated.go` and Console's image defaults must
match that inventory. Console receives language choices through Region's
`/v2/cluster/langVersion?build_strategy=cnb`; it has no separate static language
catalog. Pass the exact Console checkout to the verifier to bind its source bytes.

The reusable workflow exports `cnb_candidate_ref_ap` as an `offline_wire`
`APGZ:` encoded typed GitHub Artifact reference. Manual runs retain the same
`candidate-receipt.json` in
`cnb-online-candidate-receipt-<run_id>-<attempt>`. Its exact schema is:

```text
schema_version: 1
kind: rainbond-cnb-online-candidate/v1
version, snapshot
producer: {repository, run_id, attempt, source_sha, workflow_path}
manifest_ref, lock_ref, checksum_ref:
  {kind: github_artifact, repository, run_id, attempt, artifact_id,
   name, file, sha256, size}
```

All three file references point to the original
`cnb-online-ready-<run_id>-<attempt>` Artifact. The receipt creator rechecks the
complete candidate, original checksum sidecar and actual Artifact producer. The
consumer must fetch those exact bytes, validate the typed references, require a
successful original prepare run at the expected source SHA, inspect its two
native jobs, and rerun the target-version verifier. A receipt locates evidence;
it does not replace native acceptance, source review or release approval.
Artifacts expire after 14 days; offline/final delivery must retain their own
verified immutable evidence before that boundary.

Generation does not activate an imported environment. Runtime Snapshot/Bootstrap
storage and frozen build requests retain the environment selected by the separate
import/activation protocol across platform upgrades and restarts. A new compiled
catalog must not overwrite an already active or frozen environment.

## One-time configuration

Set repository variables:

This pipeline supports public candidate images. Preparation checks every completed
image using an empty registry authentication store before emitting its inventory;
the isolated BuildKit/Kind and PHP assessment jobs also read anonymously. Configure
`CNB_REGISTRY` so the candidate images are publicly readable. Private candidate
registry transport is outside this version's supported scope and fails preparation.

| Variable | Value |
|---|---|
| `CNB_REGISTRY` | Publicly readable registry namespace for new candidate images, e.g. `docker.io/rainbond` |
| `CNB_PUBLIC_BASE` | HTTPS prefix mapped to the TOS prefix below, e.g. `https://buildpack.example.com/cnb` |
| `CNB_TOS_PREFIX` | Corresponding `tos://bucket/cnb` prefix; pipeline only appends `releases/<snapshot>/...` |
| `CNB_TOS_ENDPOINT`, `CNB_TOS_REGION` | TOS endpoint and region |
| `TOSUTIL_URL`, `TOSUTIL_SHA256` | Trusted HTTPS client distribution and its SHA256 |
| `RELEASE_CONSOLE_REPO` | Optional Console fork for rehearsal |

Candidate image jobs reuse the existing `release-v6` environment's
`DOCKER_USERNAME` / `DOCKER_PASSWORD`; repository `CNB_REGISTRY_USERNAME` /
`CNB_REGISTRY_PASSWORD` can explicitly override these as a complete pair. Partial
pairs are rejected. Docker Hub fallback credentials are sent only to Docker Hub
hosts; other registry hosts require the dedicated pair for publishing, while
optional public reads stay anonymous. Configure the dedicated
`cnb-release` environment with `CNB_TOS_ACCESS_KEY` / `CNB_TOS_SECRET_KEY` and its
TOS variables. Scope this account to the candidate
image namespace and snapshot prefix. Do not expand the existing release-publish
account (which only writes install/feed objects). Temporary Docker, skopeo and TOS
configurations are isolated to this job and removed on exit.

`CROSS_REPO_RELEASE_TOKEN` needs Console contents/pull-request write permission.
Enable Actions to create PRs for the platform's `GITHUB_TOKEN`. These PRs follow
normal branch protection; the pipeline does not merge them or bypass review.

The private `goodrain/rainbond-multica-skills` repository owns the release
assistant's workflow allow-list. A source-preserving updater is included:

```sh
python3 hack/cnb-release/update_release_skill.py --root /path/to/rainbond-multica-skills
# Inspect the diff, then apply locally and submit through normal review:
python3 hack/cnb-release/update_release_skill.py --root /path/to/rainbond-multica-skills --write
```

It inserts dependency preparation before E2E and permits only the new preparation
workflow. It preserves human E2E authorization, normal PR review and both formal
publication approvals. Run it against the private source checkout and merge that
change after this workflow is available; editing the Multica page directly will
be overwritten by its normal repository sync.

Fork rehearsals must use their own registry namespace, bucket/prefix and public
base. Do not point a rehearsal at production write credentials. The resolver and
tests are read-only; the build/publish stage performs the configured writes.

## Locked Go tool installation

Each tool keeps its full executable import path in `module`, while `module_root`
and the relative main `package` identify the versioned Go module independently.
Resolution queries the declared module root; it does not infer it by splitting
`/cmd/`. The `govulncheck` executable import remains available to the isolated
source scanner.

Prepare, native smoke and the builder diagnostic use the same installer:

```sh
python3 hack/cnb-release/release.py install-tools --lock hack/cnb-release/lock.json
```

The installer requires the official Go proxy and checksum database. Ordinary
CLI tools keep their versioned executable import installation (`go install
module@version`). Pack explicitly selects `install_from_source`: download the
exact locked module, then run `go install -mod=readonly` from that verified
source directory, preserving upstream `go.mod` replacements. Pack 0.40.11 has
its main package at the module root and an official replacement, so installing
`cmd/pack@version` or merely changing that to `module@version` does not work.
Its official `pkg/client.Version` linker symbol is set to the locked release;
otherwise a source build reports `0.0.0`. The locked Go toolchain must already
be selected. A prior lock without the explicit source contract must be freshly
resolved rather than edited in place.

## Local validation

```sh
python3.11 -m unittest discover -s hack/cnb-release -p '*_test.py'
python3 scripts/validate_test_manifest.py --repo-root . --manifest test-manifest.json
go test ./builder/parser/code ./builder/build/cnb ./db/mysql ./util/constants
go build ./...
go vet ./...
```

`util/constants/cnb_release_generated.go` retains `legacy-bootstrap` until the
first complete prepared release. Its BuildKit and PHP pins identify candidates
that passed their actual native source, strict scan and runtime checks; the Noble
Builder and the complete package/readiness record still come from preparation.
No fictional digest or offline upload receipt is checked into the bootstrap.

### Server transport and incremental resources

Normal preparation uses the dedicated server for TOS writes and offline archive
construction. Configure `CNB_TRANSFER_SSH_HOST`, `CNB_TRANSFER_SSH_PORT`,
`CNB_TRANSFER_SSH_USER`, `CNB_TRANSFER_SSH_PASSWORD` and
`CNB_TRANSFER_SSH_HOST_KEY` as Actions Secrets; the host key is the two-field
`ssh-ed25519` public key. Connection values are never committed to workflows.
The existing dedicated CNB TOS pair remains in `cnb-release`.

The relay verifies the previous committed Ready manifest and its original lock,
then checks current and previous snapshot resources by complete upstream hashes.
GitHub downloads only missing external SDKs and OCI blobs. Original public images
under the explicitly allowed `registry.cn-hangzhou.aliyuncs.com/goodrain/`
namespace may supply their exact original blobs directly to the server through a
checksum-verified native crane tool. Foreign sources stay on GitHub.

One SSH stdio session holds `~/cnb-transfer/.cnb-pack.lock` across the whole
transaction. Up to four independent digest transfers require its exact global
disk reservation, per-digest locks and durable SHA-checked acknowledgements.
Artifacts are packed only from the current explicit inventory. Raw files received
by this transaction are released only after authenticated and public whole-object
verification and their last active reference; shared caches and cloud objects are
preserved. AMD64 and ARM64 archive transactions use the same lease.

The official TOS client creates its encrypted configuration in a fresh private
file on the disposable Actions runner. The relay removes that file before SSH;
the server uses a sealed Linux memfd and never writes a credential configuration
to persistent disk. A readonly compatibility gate runs before large incoming
transfers. A fresh environment needs an explicitly verifiable existing object or
previous Ready publication for this gate.

Phase summaries record UTC start/end epoch milliseconds, monotonic durations,
byte counts and fixed runner/architecture labels. Concurrent workers and nested
TOS phases overlap, so use outer wall time rather than summing every row. A final
read-only timing job also lists all numbered Actions steps, including failures.

### Builder capability image config label

Newly prepared Builders carry `io.rainbond.cnb.capabilities` in each supported
Linux child image's `config.Labels`. An index has no shared image config. Select
the actual architecture's child manifest, then read its config; no container or
filesystem layer is needed to read this label. Registry names are not part of the
contract and a digest-preserving copy retains it.

Schema 1 uses compact JSON with sorted keys and this exact field set:

```json
{"architecture":"amd64","languages":{"php":[{"default":true,"version":"8.3"}]},"release":"v6.13.0-release","schema_version":1,"snapshot":"0123456789abcdef"}
```

This is an illustrative shape, not a published image or a support-version table.
`release` and the 16-character hexadecimal `snapshot` reuse the dependency lock
identity. `architecture` is `amd64` or `arm64` and must match the Linux image
config. `languages` maps the existing language names (`java`, `nodejs`, `python`,
`golang`, `dotnet`, `php`) to nonempty arrays of `{version, default}` records,
ordered numerically with exactly one default per language. Versions keep the
existing inventory normalization: Java major, full Node.js version, and
major.minor for the other languages. The ordinary Builder describes its available
non-PHP languages; the separate PHP Builder describes only PHP. An absent
language is unsupported by that image. PHP architecture scope comes from the
actual PHP Builder, independently of the Run image.

Generation inspects each completed Builder's Buildpack metadata, root order and
SDK dependency inventory. Each child retains its actual versions, including any
versions outside the cross-architecture intersection used by the compatibility
catalog. Defaults use the existing release policy and verified declared-default
fallback. No Buildpack revision is substituted for a language runtime version.

The label contains neither an image digest nor the full release manifest. The
snapshot identifies the independent dependency lock, avoiding a self-referencing
digest. Labeling preserves every other config field and all layer descriptors.
The repaired PHP candidate is labeled before its strict scan; publication and
later assembly verify that exact label without mutating its scanned image.
Other Builder children are labeled through a metadata-only OCI layout pushed to
the same repository (existing layer blobs must already be there). Only after
labeling are final child and index identities written into the base manifest.
The hosted and server packaging paths, native checks, scans, copies and OCI
archives consume those final references. Old locks must be explicitly refreshed
because the capability producer is included in `preparer_sha256`.

The generated Go catalog remains as a compatibility output. This producer change
does not implement runtime discovery, API/CM synchronization, SDK node readiness,
ROI consumption, or automatic page refresh.
