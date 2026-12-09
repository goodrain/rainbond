# Offline update package publisher

Build a signed platform or CNB environment archive from release assets that have
already passed compatibility and runtime checks. This command does not download
images, invent language versions, or generate signing keys.

```sh
go run ./cmd/offline-package \
  -source ./prepared-payload \
  -manifest ./bundle-config.json \
  -key "$OFFLINE_SIGNING_KEY_FILE" \
  -output ./update.tar
```

The signing key must be an owner-only regular file outside `prepared-payload`.
Accepted formats are an Ed25519 seed, full Ed25519 private key, or PKCS8 PEM.
Provision the corresponding trusted public key separately on the receiving
platform; a public key shipped inside the archive does not establish trust.

`bundle-config.json` uses `pkg/offlinebundle.Manifest`. Set `schema_version: 1`,
`protocol: 1`, the publishing `key_id`, `platform_range`, supported
`architectures`, and `kind` (`platform` or `build-environment`). The command
generates the complete `files` map from the source directory, signs the canonical
manifest, and adds `bundle.json` and `bundle.sig`. Do not place those two files in
the payload source.

For platform packages, `components` maps supported RbdComponent names to
immutable image references (`reference` with `@sha256:`) and their
`architectures`. Include the original OCI layout in `images/` with its complete
manifest/index and blobs. `required_components` declares the necessary matching
components; it must not name missing package components.

For build environments, include the existing release pipeline's
`cnb-release.json`, its `.sha256` file, the OCI layout, and all dependency packages
referenced by the CNB inventory. `cnb_manifest`, `images_path`, and
`dependencies_path` select their relative paths (defaults: `cnb-release.json`,
`images`, and `packages`). Language versions are taken from that verified
inventory rather than typed into the upload page.

The completed archive is inspected with the same verifier used by the platform
before publishing. Unsafe paths, links, mismatched content, incomplete images, or
invalid metadata fail without leaving the requested output file. Existing output
files are never overwritten. Successful output reports only the archive SHA256,
byte size, and number of payload files.
