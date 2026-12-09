# Release acceptance

Run the real platform acceptance only in the official native main-dispatch
workflow `.github/workflows/release-613-acceptance.yml`. Developer machines and
customer clusters are rejected. No release or feed is published by these tools.

```sh
python3 hack/upgrade-validation/release_acceptance.py run \
  --version v6.13.0-release \
  --producer-ref-ap "$PRODUCER_REF_AP" \
  --offline-set-ref-ap "$OFFLINE_SET_REF_AP" \
  --acceptance-inputs-ref-ap "$ACCEPTANCE_INPUTS_REF_AP" \
  --negative-inputs-ref-ap "$NEGATIVE_INPUTS_REF_AP" \
  --architecture "$ARCHITECTURE" --output "$RUNNER_TEMP/release-acceptance"
```

The producer reference points at the original completed native16 release
candidate. Offline metadata accepts the existing GitHub artifact or fixed
buildpack HTTPS immutable typed reference to `continuation-result.json`.
Its original continuation/native jobs, production descriptor, CNB lock and
candidate provenance are rechecked. The existing native consumer materializes
and verifies input bytes; its tool-only result never proves platform deployment.

`hack/offline-acceptance-assets/assets.py verify` supplies a separately verified
official 6.12 cold folder, signed environments A/B, platform package and real
internal dependency fixtures. Public trust must match the protected
`OFFLINE_ACCEPTANCE_PUBLIC_TRUST_SHA256` runner setting. Secrets are neither
accepted in command arguments nor written to the report. Missing assets fail
before installation. No user cache is deleted to satisfy resource checks.

Pure official 6.12 has no snapshot/package API. Its first offline migration uses
the supported external path with maintenance and old-queue drain evidence.
After capability bootstrap, A/B queue/in-flight/retry freezing is a separate
scenario. It cannot establish that old requests lacking environment metadata
were frozen. Applying the same-image signed package proves transport and
idempotence, not replacement with another candidate.

Execution prepares authenticated metadata, the five pinned private helpers and
tools outside the platform. A private privileged/systemd container then receives
only a dedicated writable workspace and hash-checked read-only inputs. The outer
runner's temporary authentication and command files are not mounted. All tracked
source bytes are checked against their original Git blobs before launch and in
the child; Git rewrites, credentials and extra execution files are rejected.

The child performs ROI installation, original Chart configuration, signed A/B
import/activation, six-language dependency builds, actual Builder/Run and global
BuildKit image checks, PVC watermark replacement checks, original-request
freezing and recovery scenarios. CNI hook priority and actual application-Pod
IPv4/IPv6/DNS rejection plus working internal DNS/HTTP are required; host curl
alone cannot establish platform isolation. Public observations retain their
original bytes in bounded JSON carriers, never private sessions or SQL backups.

This checkpoint is **not full acceptance-ready**. The separate controlled
official-6.12 first-migration journey and measured database/configuration restore
remain mandatory source work; `upgrade_passed` and `rollback_passed` cannot yet
become true through this checkpoint. Their follow-up implementation must use the
reviewed retained-MQ boundary and real private restore points. Missing genuine
signed negative-case assets also remain pending. No unit, component fixture or
kernel-only smoke result may authorize a release.

Ordinary upgrade feeds and signed platform packages update exactly API, Chaos,
Worker and Console. MQ is omitted by the real publisher before signing; a
consumer never edits a signed manifest. Full installation still includes the
candidate MQ. `mq_retention.capture/verify` checks the original MQ CR/spec,
workload template and Pod/container/start/restart identity through the ordinary
journey, even when its image digest happens to match. An original broker must
not be described as a fifth upgraded candidate.

The isolated tool image requires the reviewed public environment inputs
`ACCEPTANCE_CONTAINER_BASE_IMAGE`, `ACCEPTANCE_CONTAINER_TOOL_LOCK` and
`ACCEPTANCE_CONTAINER_TOOL_LOCK_SHA256`. The lock is the regular repository file
`hack/upgrade-validation/fixtures/native-tools-lock.json`; cached native base
preparation belongs to the outer workflow, without an implicit pull fallback.
It fixes the official Ubuntu snapshot, per-architecture package versions and
official Helm archive hashes. APT still verifies the Ubuntu archive signature.

## Immutable artifact sequence

1. A successful `run` writes `child-draft.json`, `package-set.json` and bounded
   `evidence/*.json`. Upload only these metadata files as the evidence artifact.
2. Seal against the original upload, then upload `child.json` separately:

   ```sh
   python3 hack/upgrade-validation/acceptance_receipt.py seal \
     --producer-ref-ap "$PRODUCER_REF_AP" --directory "$DIRECTORY" \
     --artifact-id "$ARTIFACT_ID" --artifact-name "$ARTIFACT_NAME" \
     --output "$SEALED_DIRECTORY/child.json"
   ```

3. `bind --directory DIR --artifact-id ID --artifact-name NAME --output-ref REF`
   compares local and original uploaded bytes and creates the child typed ref.
   `--file` defaults to `child.json`; use `aggregate.json` after aggregation.
4. `assemble --producer-ref-ap AP --parts parts.json --output aggregate.json`
   requires a JSON map `{amd64: typedRef, arm64: typedRef}` and both actual native
   jobs already successful. It permits its own aggregate job to be in progress.
5. Upload and bind the aggregate independently. Formal publication validates
   the entire successful parent run and aggregate job afterwards.

`seal` and `assemble` require original `evidence/runtime-result.json` with the
runtime kind and every check actually true. Database-only evidence, asset
closure and arbitrary diagnostic JSON cannot replace it. Same run/attempt,
five repository SHAs, original producer file hash, CNB manifest/lock and all
registry references remain bound; no synthetic producer file ref is generated.

The independent local MySQL migration runner and its privacy/cleanup constraints
are documented in [migrations/README.md](migrations/README.md). Its receipts
always say `database_only=true` and `platform_deployed=false`.
