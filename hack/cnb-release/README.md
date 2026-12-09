# CNB catalog update

`.github/workflows/cnb-update.yml` keeps the platform's CNB builder catalog current.
It runs every Monday (and on demand), and only opens pull requests: one here and one
in `goodrain/rainbond-console`. A maintainer reviews and merges them; the workflow never
merges, tags or releases anything.

The Go runtime reads only `util/constants/cnb_release_generated.go`. That file is
generated from `cnb-catalog.json` by `platform_sync.py`; do not edit either by hand.

## What a run does

| Job | Work |
| --- | --- |
| detect | `resolve.py` resolves the newest inputs (fork heads, Paketo buildpacks, Noble build/run pair, PHP Jammy builder and its run image, lifecycle, BuildKit, pnpm) and compares them with `inputs` in the committed catalog. Stops here unless something changed or `force` is set. |
| buildpacks | `build.py sources` fetches the four forks at the resolved commits, the forks' `scripts/build.sh` compiles pnpm-install/pnpm-start (before any registry login), `build.py buildpacks` packages them and the nodejs composite, and copies the Noble run image, PHP builder/run and BuildKit to Aliyun with their upstream digests. |
| builder | `build.py builder` creates the builder for one architecture on its native runner. |
| manifest-list | `build.py index` joins both architectures into `ubuntu-noble-builder:<tag>`. |
| catalog | `catalog.py inspect` reads buildpack metadata from the builder images, writes `cnb-catalog.json` and regenerates the Go constants. |
| mirror | `mirror.py` downloads every dependency, checks it against the builder metadata checksum and uploads it to `<CNB_TOS_PREFIX>/releases/<snapshot>/dependencies/<url-path>`. Existing objects are skipped. |
| verify | `smoke.py` builds and runs Java, Go, Python, .NET, PHP (amd64 only), npm, pnpm, Yarn and Nginx apps on both native runners, using the new mirror. |
| go-test | Go tests for the packages that read the regenerated constants. |
| scan | Trivy HIGH/CRITICAL scan of every image. Report only, never blocks. |
| pr | Opens or updates `automation/cnb-catalog-update` here and in rainbond-console. The body lists added and **removed** language versions, image references and the scan summary. Removed versions are retired in the UI by the db/mysql catalog sync after merge. |

Image tags are `cnb.<snapshot>.<run id>.<attempt>` under
`registry.cn-hangzhou.aliyuncs.com/goodrain/`; the catalog pins every image by digest.

## Policy

`policy.json` holds what a human decides:

- `defaults`: the default version per language. If the new builder no longer offers one,
  the run fails and asks for a policy update.
- `minimum_versions`: versions below these are not offered in the UI (for example, Node.js
  versions that are end of life but still shipped by Paketo).
- `sources`: the fork repositories and the ref to build from. Override a ref for one run
  with the workflow's `*_ref` inputs.
- `buildkit`: the BuildKit range reviewed for compatibility.

## Catalog identity

- `snapshot` is the first 16 hex digits of `lock_sha256`, the SHA256 of the canonical
  resolved inputs (`inputs`). It names the dependency mirror directory.
- `CNBReleaseManifestSHA256` is the SHA256 of the canonical catalog JSON. The catalog
  seeded from the previous pipeline pins the old value in `manifest_sha256`; catalogs
  written by the workflow do not have that field.

## Local checks

```bash
python3 -m unittest discover -s hack/cnb-release -p '*_test.py'
python3 hack/cnb-release/platform_sync.py --check   # Go constants match the catalog
```
