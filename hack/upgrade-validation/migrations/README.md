# Core MySQL migration acceptance

This runner starts one dedicated MySQL container and volume with synthetic data.
It exercises the real `db/mysql.CreateManager` from the official 6.12 commit
`b75eabebf676b0a7bd5ed3956ba122e199ea2f3c` and a fixed candidate commit.
It does **not** install or upgrade a Rainbond platform, exercise Console migrations,
or replace the online/offline application acceptance matrix.

Requirements: Python 3.12+, Docker, a compatible Go toolchain and its module cache,
a **clean** local Rainbond Git checkout containing both commits, and a locally
cached MySQL image addressed by its full `repository@sha256` or `sha256` image ID.
The runner does not pull images or fetch source. `GOPROXY=off`, `GOSUMDB=off`,
`GOTOOLCHAIN=local` and `-mod=readonly` prevent implicit dependency/toolchain
installation. Missing cached inputs fail the run.

```sh
python3 hack/upgrade-validation/migrations/mysql_runner.py \
  --candidate-source "$CLEAN_RAINBOND_CHECKOUT" \
  --candidate-sha "$CANDIDATE_FULL_SHA" \
  --mysql-image "$CACHED_MYSQL_DIGEST_REFERENCE" \
  --go "$GO_BINARY" \
  --output "$NEW_EMPTY_EVIDENCE_DIRECTORY"
```

`--candidate-sha` is optional and otherwise uses the clean checkout's full HEAD.
Both source modules are exported with `git archive` into temporary directories;
the runner never checks out a branch or changes the supplied source. `--go`
defaults to `go` on PATH. `--output` must be absent or empty and cannot be a
symlink. Each invocation has uniquely labelled resources and a random loopback
port. The final TCP server must answer `SELECT 1` against the actual test database;
a temporary initialization socket is insufficient.

The five stages are:

1. Start 6.12 and seed one custom hidden, disabled CNB Java version.
2. Start the candidate against that database.
3. Start the candidate again and compare policy hashes and row counts.
4. Remove the required language unique index, then start the candidate with a
   user granted only SELECT/INSERT/UPDATE/DELETE. Startup must fail, the index
   must remain absent, and no additional language seeds may be written.
5. Start the candidate with root permissions and confirm schema recovery,
   no duplicate groups, and the exact policy hash recorded before injection.

If product startup rejects migration, the probe opens a separate GORM connection
only to execute the evidence SELECTs. It does not call startup again or repair
anything in this collection path. Semantic check failures do not skip later
stages. Recovery is attempted even after injection/probe errors. Removal checks
the exact run label before deleting each resource and checks deletion exit codes.

Only structured counts, booleans, source/image identities and hashes are saved.
Random database credentials live in process memory and a temporary mode-0600
file. They are passed to SQL over stdin, never in process arguments or evidence.
Raw product/build/MySQL logs, SQL statements and connection strings are not saved
or printed. Resources and the temporary credential file are removed on normal
completion and handled exceptions; forcibly killing the runner may interrupt
cleanup. It deliberately has no global Docker prune operation.

`mysql-receipt.json` has kind `rainbond-upgrade-mysql-evidence-v1`, always declares
`database_only=true` and `platform_deployed=false`, and references every recorded
phase JSON by SHA-256. `complete=true` requires all checks and resource cleanup.
Exit codes are 0 for all checks passing, 1 for a recorded failed/incomplete run,
and 2 when validation/preparation prevents starting a run. An expected rejection
in stage 4 is a measured product result (`startup_succeeded=false`), not a probe
process failure; its exit code is zero when evidence collection succeeds.

Run the lightweight runner checks without Docker:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s hack/upgrade-validation/migrations -p '*_test.py' -v
```
