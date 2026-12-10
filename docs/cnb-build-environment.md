# CNB build environment

The API selects and prepares the source build environment once per process
startup. The platform build freezes the default `CNBBuilderImage` and
`CNBRunImage` references, including their digests, before compiling the API.
Runtime language versions come from `io.rainbond.cnb.capabilities` in each target
architecture's Builder image config. The compiled language table and imported
ConfigMaps do not control new source builds.

Administrators may set `CNB_BUILDER_IMAGE` and `CNB_RUN_IMAGE` in the existing
`rbd-api` RbdComponent `spec.env`. Each variable independently overrides its
compiled source. Configure these on the API; chaos executes the API's selected
images and versions. Explicit sources are resolved on every API restart, even
when their tag also exists in the internal registry. Missing or unreachable
sources fail preparation without selecting a different version. Source registry
authentication uses the existing registry/keychain configuration.

The target uses the existing RainbondCluster `spec.imageHub` domain, port,
namespace and authentication. Its dedicated repositories are
`ubuntu-noble-builder` and `ubuntu-noble-run`. Ordinary source tags are retained;
digest-only sources map to `sha256-<digest hex>`. A custom `latest` source maps to
`source-latest-<first 16 hex characters of the source repository SHA256>`; every
build still uses the resolved full digest. Old Slug repositories are separate.

For compiled defaults, the API first checks for the exact image content in the
internal registry. If present, it reads only that registry, so an offline start
needs no upstream access. Missing content is synchronized as a complete image
index, including all target architectures. Preparation reads the actual target
Builder configs after both copies succeed. Missing/invalid capability Labels are
unsupported; an old version table is never substituted.

Base API health and CNB readiness are separate. Registry preparation runs in the
background with a ten-minute image operation deadline. Existing API functions
remain available while CNB is preparing or has failed. The existing
`GET /v2/cluster/langVersion?build_strategy=cnb` returns HTTP 503 and a bounded,
sanitized reason until the complete image pair and language inventory are ready.
This request never downloads images. Optional `architecture=amd64` or `arm64`
selects the effective architecture default while retaining per-version support
and administrator prohibitions.

Offline installers must first populate the internal registry and matching node
SDK resources, then restart the API once to rebuild its memory catalog. They
must use base API health, rather than CNB readiness, for any earlier API work;
waiting for CNB readiness before importing its images would create a cycle.
No new upload endpoint, ConfigMap controller, or refresh service is required.
Changing source configuration or retrying a failed preparation also requires an
API restart.

API build admission resolves the target language version using this same
inventory and existing administrator policy. The existing source-build task adds
`cnb_builder_image` and `cnb_run_image`, both digest-pinned, alongside the resolved
`runtime`. Chaos validates these fields and executes them unchanged. Older
queued CNB requests without them must be resubmitted. Build history and registry
cleanup reference protection retain both images.

`BP_DEPENDENCY_MIRROR` and the node-local offline marker retain their existing
behavior. Image request fields do not replace the node's dependency source.
Custom image owners must provide matching dependencies. Legacy snapshot/import
and release proof machinery remains available as evidence but cannot override
the current API memory selection.
