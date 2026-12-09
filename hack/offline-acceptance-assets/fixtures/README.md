# Internal dependency fixtures

These tiny, authored packages exercise real dependency resolution. The npm tarball,
pip wheel, Go module zip, Maven resource JAR, NuGet build-transitive package, and
Composer archive all provide the same marker: `rainbond-offline-dependency-1.0.0`.
They contain no credentials and require no public package when served internally.

Generate the complete fixture tree before isolating the acceptance network:

```sh
python3 hack/offline-acceptance-assets/fixture_server.py prepare --output /tmp/internal-fixtures
python3 hack/offline-acceptance-assets/fixture_server.py hydrate-maven --root /tmp/internal-fixtures
```

`hydrate-maven` is a connected producer step, requires Maven, uses an isolated local
repository, and captures the pinned lifecycle plugins and their actual transitive
JAR/POM bytes from Maven Central. Publish the resulting `fixture-lock.json` and
all listed files as one immutable artifact; bind its raw hash and original producer
run/attempt/job in the assets descriptor. Missing Maven closure blocks Maven cold
builds. Do not run hydration in the disconnected acceptance phase.

Serve inside the acceptance network, using only a private interface:

```sh
python3 hack/offline-acceptance-assets/fixture_server.py serve --root /tmp/internal-fixtures --bind 10.0.0.2 --port 8080
python3 hack/offline-acceptance-assets/cold_build.py --root /tmp/internal-fixtures --language npm --mirror-url http://10.0.0.2:8080 --output /tmp/new-npm-build
```

Other `--language` values are `pip`, `go`, `maven`, `nuget`, and `composer`.
Each invocation requires a new output directory and assigns fresh HOME and cache
paths there. No existing user cache is read or deleted. NuGet requires the matching
.NET SDK/reference packs already in the signed environment; pass the supported
`--dotnet-framework net10.0` (or `net8.0`/`net9.0`) explicitly. Composer/PHP is only
part of the AMD64 acceptance matrix. Maven and Composer binaries must already be
installed in the selected signed environment; this helper never bootstraps tools.

After replacing `@MIRROR@` in package manifests, the same sample sources can be
submitted through the existing Rainbond source-build API. `PORT` enables an HTTP
service returning the consumed marker. Maven packages an executable JAR; PHP uses
its checked-in Procfile. Binding source fixture bytes and dependency-lock bytes
must precede building the service image. Actual push, pull, pod imageID, HTTP,
and SDK/environment identity are acceptance-runner evidence.

The server only serves hash-locked paths and fixed repository metadata. It never
proxies public repositories or lists directories. Acceptance must enforce and
prove outbound network blocking itself, including IPv6 and DNS, permit only this
internal source, and start with empty platform/build caches. A local helper success
has `egress_isolation_verified=false` and `platform_deployed=false`; it is auxiliary
package-consumption evidence and cannot satisfy offline deployment release gates.

Available local integration verification covered npm, pip, Go, and NuGet/.NET8
with actual dependency consumption and HTTP responses. Maven/Composer require
their toolchains and must run on the real acceptance runner before claiming those
language builds passed.
