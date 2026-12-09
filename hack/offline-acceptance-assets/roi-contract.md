# ROI cold installation contract

This directory uses the existing official ROI installation format. A signed
ordinary platform update containing four components retains the existing MQ.
The initial installation instead needs the complete platform inventory including
the new MQ, plus Kubernetes, Operator, storage, database, registry and system
images. These are separate producer scopes.

The package authority inspected for this contract is `goodrain/roi` commit
`9ff791864b6e9ca05820da3961032d85d5cf3436` (private source). Its default cluster
is RKE2 `v1.30.4+rke2r1`. Do not describe this ROI path as a k3s installation.
The separate advertised standalone `rainbond:<release>-k3s` installation still
requires its own acceptance evidence.

A native architecture folder contains:

```text
roi
cluster.yaml                         # supplied locally; do not archive credentials
offline-packages/
  install.sh
  rke2.linux-<architecture>.tar.gz
  rke2-images.linux-<architecture>.tar.zst
  sha256sum-<architecture>.txt
  rke2-images-calico.linux-<architecture>.tar.zst # when Calico selected
  rainbond.tgz
  rainbond-images-<architecture>.tar.zst
  mysql-14.0.3.tgz                   # when bundled MySQL selected
  nfs-subdir-external-provisioner-4.0.18.tgz # when NFS storage class selected
```

Every archive, script, chart and executable must have its complete download
size and SHA256 fixed before materialization. Require the checksum manifest
even though old ROI native install permits a missing one and may attempt a
network download. A HEAD response, ETag, version tag or old test descriptor is
not a complete download hash. Validate the platform archive OCI graph against
the selected chart, source revisions and per-architecture image metadata.

A heterogeneous folder uses `rke2-images-multiarch.tar.zst`,
`rainbond-images-multiarch.tar.zst` and (for Calico)
`rke2-images-calico-multiarch.tar.zst`, plus both architecture binaries,
checksum manifests and `rke2-runtime-bootstrap-{amd64,arm64}.tar.zst`. The
acceptance jobs use separate native architecture folders rather than this
mixed format.

On an isolated supported Linux host, configure `cluster.yaml` using ROI's
existing schema, with `rainbond.version` matching the locked release and
`installMode.offlinePkgDir: ./offline-packages`. Keep SSH credentials in the operator's protected local configuration.
After the new producer verifier has checked the whole folder:

```sh
cd "$VERIFIED_INSTALL_DIRECTORY"
sudo ./roi up --mode offline --file "$CLUSTER_CONFIG"
```

`roi up` uses `--file` / `-f`. The older Core `test-install.sh` wrapper passes
`--config`, which is not a flag of this pinned ROI `up` command. Do not reuse
that wrapper as proof that the official installation path executes.

CNB setup in the old ROI tool has a distinct command:

```sh
sudo ./roi addon sourcebuild --config "$CLUSTER_CONFIG" --arch "$ARCHITECTURE"
```

This only installs the ROI CNB resources described by its original package
manifest. For the new signed environment manager, use the existing platform
package import, environment import and explicit activation APIs from the
combined offline implementation. Import must not implicitly activate A or B.
Official 6.12 does not contain the new offline package or environment manager
APIs. The acceptance runner therefore performs official 6.12 installation →
maintenance and actual old queue drain → the existing external Helm upgrade
using the fixed normal candidate → the new protocol signed platform self-update
→ signed environment A import and explicit activation → signed environment B
import and explicit activation. It records actual imageIDs and build outputs.
The first external Helm upgrade is not represented as a signed-tar upgrade.
This directory must not implement another upgrade controller.

`baseline-6.12.json` is a historical input lock, not an acceptance receipt. Its
`complete` field remains false while any required hash, executable identity,
OCI inventory or original native image producer binding is unresolved. The public 6.12
release reuses the original version tag after a Console fix on 2026-11-25;
therefore mutable tag names alone cannot identify a cold baseline. Historical
GitHub release assets contain no uploaded offline archives; public TOS/CDN
archives and checksums must be bound separately. Missing upstream archive
checksum sidecars are explicit unresolved inputs, never synthesized signatures.

The checked-in 6.12 lock now closes both native cold installation folders.
Both official platform archives were downloaded in full, hashed and inspected;
all fourteen native platform image manifests match original successful release
`45541826600`, attempt `1`, job and artifact evidence. The external official
chart has thirty matching files at its pinned source tag (Chart.yaml compared
semantically, other files byte for byte). The old Console image embedded a
separate Chart clone from `main` and did not attest its commit; that origin
remains explicitly unknown. It is not substituted for the external chart used
by this installation contract. `complete=true` describes the input closure
only. The native SDK payloads still undergo complete hash verification during
materialization; no installed platform or passing upgrade is claimed.
