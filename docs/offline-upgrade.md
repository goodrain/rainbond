# Offline platform updates and CNB environments

The platform administrator entry is **Enterprise settings → Version upgrade**.
Online upgrade remains available. The new tabs update one selected cluster at a
time: **Offline platform upgrade** and **Build environments**.

## Install the baseline capability

The API and chaos images must include this implementation before uploaded
packages can be consumed. An older platform without the entry and package
protocol needs its first baseline update through its existing installation
method. A stock 6.12 UI/API has no upload, import, activation or build-snapshot
endpoints. The first transition uses the existing external offline ROI/Helm
installation/update procedure with the complete baseline resources (including
Kubernetes/operator assets where required), backup and recovery instructions.
A five-component signed update archive is not a full installation bundle.

Before that first transition, close new build submissions and drain running
builds and the old queue. A stock 6.12 message without a snapshot cannot be
assumed to preserve an environment across replacement. Resume submissions only
after the baseline and resource checks pass. Retained queued/running environment
freezing is supported and must be tested for transitions A to B where both
baselines already implement this protocol; it is not a retroactive guarantee
for old 6.12 messages. Do not run the sourcebuild smoke wrapper as an upgrade.

Enable durable package storage when installing/updating the matching operator
and chart:

```yaml
offlineUpgrade:
  enabled: true
  storageGi: 50
  storageClass: ""
  existingClaim: ""
  runnerImage: ""
  registry: ""
```

For a single API replica the operator provisions `rbd-offline-packages` using its
configured storage class. For API replicas on different nodes, supply an existing
ReadWriteMany claim using `existingClaim`; a local ReadWriteOnce claim is not
suitable for that topology. A ReadWriteOncePod claim cannot be shared by the API
and coordinator. API self-update additionally checks that a ReadWriteOnce volume
is pinned to the current API node, or requires a shared ReadWriteMany volume. The API and coordinator mount the claim at
`/offline-upgrades`. Existing installations are unchanged until this capability
is enabled. A missing/unbound volume prevents uploads and execution.

The runner uses an immutable API image already available to the cluster. If the
container runtime exposes only a bare image ID that cannot be matched to an
internal registry manifest, set `runnerImage` to the verified internal API image
with its digest. For heterogeneous nodes use its complete multi-architecture
index. The preflight reports an unavailable/unverified runner rather than trying
to resolve an external mutable tag during the offline update. `registry` can
select a different internal registry prefix.

Configure sufficient space for the original archive and extracted payloads.
Uploads have a 40 GiB archive ceiling; this does not mean that a 40 GiB archive
will fit in a 50 GiB volume after decompression. Check the capacity required by
the actual release assets.

## Trust the publisher

Package verification uses the cluster-local ConfigMap `rbd-offline-trust` in
`rbd-system` (or the configured Rainbond namespace). Each data key is a publisher
`key_id`; its value is the base64-encoded 32-byte Ed25519 public key supplied by
the controlled release system. Install the public verification material through
the administrator's existing configuration process.

The package itself cannot introduce a new trusted publisher. Publisher private
material remains outside the payload directory and is only read by the packaging
command from a protected file. Do not put signing material, registry credentials
or SSH credentials in package metadata, source control or operation logs.

## Prepare a platform package

Use the publisher command in [cmd/offline-package](../cmd/offline-package/README.md).
It consumes already prepared and compatibility-tested assets, produces the file
inventory, signs it and verifies the final archive with the same verifier used
by the receiving platform.

```sh
go run ./cmd/offline-package \
  -source ./prepared-payload \
  -manifest ./bundle-config.json \
  -key "$OFFLINE_SIGNING_KEY_FILE" \
  -output ./platform-update.tar
```

`bundle-config.json` declares schema/protocol version 1, kind `platform`, the
publisher `key_id`, package version, compatible source platform range,
architectures and the exact component-to-image digest mapping. Include complete
OCI content at `images/`. Required matching components must be present.

This entry updates existing `rbd-api`, `rbd-worker`, `rbd-chaos` and `rbd-app-ui`
resources. It can retain the currently installed `rbd-mq` identity, but refuses
an MQ image replacement: MQ currently stores queues in memory, so restarting it
would lose pending work. MQ changes require the existing external maintenance
procedure with every queue drained and appropriate recovery evidence. Consumer
pause acknowledgements or an old zero metric do not prove that drain. It does not install missing components or
update Kubernetes, databases or storage systems. Operator/CRD changes require
their normal installation procedure.

## Prepare a build environment package

Use kind `build-environment`, an independent environment version and a platform
compatibility range. Reuse the CNB release pipeline's verified
`cnb-release.json` and checksum, the exact OCI image content and the matching
dependency archives. Defaults are `images/`, `packages/` and `cnb-release.json`;
the bundle configuration can select their relative paths.

Legacy `CNB_BUILDER_IMAGE`, `CNB_RUN_IMAGE`, dependency mirror and Nginx
buildpack environment overrides must be resolved before activating an imported
environment; otherwise the package configuration and process configuration would
disagree. Preflight names conflicting variables without revealing their values.

The language inventory already comes from the builder's `buildpack.toml` and
`order.toml` metadata. The publisher and importer validate that inventory; the
administrator does not type language versions into the page.

Uploading only a builder image or an arbitrary language runtime archive is not
a complete build environment. Builder/run roles, the language catalog, target
architectures, Nginx buildpack configuration and offline dependencies belong to
the same verified environment.

## Operate the page

1. Select the target cluster and upload the corresponding tar, tar.gz or tar.zst.
   The browser sends bounded chunks and remembers the package ID. To resume
   after interruption, select the same file again; the server's committed offset
   determines the next chunk.
2. Wait for content parsing. A bare Docker/OCI image archive can show unverified
   image candidates, but cannot execute an update without the trusted release
   metadata and signature. Review component or language differences and create
   a preflight plan. An invalid, incomplete or incompatible package cannot run.
3. For a platform package, execute the plan. Only mapped components are updated;
   absence from the package means keep the current component.
4. For a build environment, **import** prepares and verifies the resources.
   **Activate** is a separate operation. Imported resources alone do not change
   the environment selected for new builds. Explicit component runtime and architecture
selections are checked against the target inventory. If project constraints are
not stored and a component has no explicit selection, compatibility checks retain
that language's prior choices instead of treating the component as unused.
5. Use operation history/logs to follow progress. API or Console connection loss
   during self-update does not itself imply that the persistent task failed.

Before a chaos image replacement, the independent executor requires an imported,
explicitly activated environment and its retained signed source archive. It rechecks the
internal image index and native image configs, the exact SDK directory mirror,
readiness/archive markers, every retained file hash and node free space. Empty
markers, missing resources, unexpected architecture or changed bytes block the
replacement. A captured bootstrap preserves identity but is not resource proof.
HTTP planning checks metadata and starts its 15-minute review window after those
checks. Expensive resource verification runs inside the durable executor before
any image patch or activation pointer change, so it does not outlive an HTTP
request timeout. Node architectures and registry-coordination prerequisites are
checked again immediately before replacement. Read-only node checks have
a bounded runtime; correct the reported condition and create a fresh plan when
preflight fails. Content inventories protect against missing/corrupt node files;
a trusted node root administrator can change the running platform itself.

The coordinator runs in an independent Kubernetes Job using an already available
API image pinned by digest. It does not depend on the old API Pod continuing to
exist. Node staging uses authenticated Kubernetes exec and fixed helper code;
uploaded archives do not supply executable installation scripts.

Accepted CNB tasks freeze their environment before entering the queue. An
environment change does not redirect those tasks to another builder or dependency
directory. Running application containers are not rebuilt or restarted by a
build environment activation.

## Failure and recovery

The receiving platform stores package metadata, plans, task phases and bounded
log summaries in Kubernetes ConfigMaps; archive bytes remain on persistent
storage. A Kubernetes Lease serializes changes to a cluster.

If a task fails, inspect the actual component/node outcomes and retry the same
task after correcting the reported condition. Already verified resources are
reused. Do not overwrite a published image tag or delete dependency directories
while retained tasks may still refer to them.

Platform image rollback is not database rollback. This entry does not perform
arbitrary reverse SQL/data migrations. New nodes must have the active
environment's dependencies before accepting source builds. Application package
dependencies such as npm, Maven, pip, Go modules and NuGet still require the
application's configured internal dependency sources.
