# Component file transfers

The persistent-volume file manager uses asynchronous download preparation and
8 MiB resumable upload chunks. Existing file-operation endpoints remain compatible.

Downloads are immutable snapshots. The browser downloads the snapshot directly;
JavaScript never buffers its contents. `GET` and `HEAD` support byte ranges,
`206`/`416`, and `If-Range` with a strong SHA-256 ETag. Use the browser download
manager to resume an interrupted download within 24 hours. Starting a new download
creates a new snapshot; the file manager also retains its last prepared link.

Uploads can be paused, stopped, or retried. After refreshing, select the same file
(or folder) again. A full-file MD5 fingerprint is computed incrementally in bounded
chunks before resume, and verified on the Region before publication. MD5 is used
for transfer integrity, not authorization. Every chunk is size/checksum validated
and only fsynced offsets are acknowledged. Existing destination files are replaced
atomically only after successful verification and the complete container write.
Earlier completed files in a folder batch remain complete if a later file fails.

## Region configuration

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `RAINBOND_FILE_TRANSFER_DIR` | `/grdata/file-transfers` | Private task metadata and payload storage |
| `RAINBOND_FILE_TRANSFER_MAX_BYTES` | `10737418240` (10 GiB) | Maximum upload file / prepared download result size |
| `RAINBOND_FILE_TRANSFER_TOTAL_BYTES` | `53687091200` (50 GiB) | Reserved storage across active tasks |

Use a persistent shared mount with working filesystem locks on **every rbd-api
replica**. Different local directories do not support cross-replica resume.
The directory must be writable by the API user and inaccessible to application
containers or untrusted users. Keep the per-file limit below the total quota.
The legacy 256 MiB limit is retained only on the legacy transfer endpoints.

Download tasks initially reserve the maximum result size, reduced to the actual
size when ready. Uploads reserve their declared size. There are at most 64 open
tasks per shared directory and 4 concurrent preparation/transfer operations per
API process. Completed uploads release their payload reservations. Expired tasks
are cleaned at startup, every 15 minutes, and before admission. In-use tasks are
protected from cleanup by a session lock. Interrupted upload tasks remain
resumable for 24 hours from creation. Orphaned preparation tasks are reclaimed
after one hour; active preparation has a 30-minute timeout.

Requests use existing Console authentication and component storage permissions.
Only native `GET`/`HEAD` artifact downloads accept the existing login cookie
without an Authorization header; writes and metadata APIs still require explicit
authorization. Task IDs alone grant no access. Every read, range, chunk and
completion is bound to the actor, tenant, component, pod, container, namespace,
volume and path. Current pod access is revalidated, so a removed/replaced pod
requires a new transfer task. Read-only volumes reject uploads.

Reverse proxies must preserve Range/If-Range/ETag/Content-Range/Content-Length and
allow the 8 MiB multipart chunk body (a 10 MiB body allowance is sufficient).
Keep streaming enabled and allow enough read timeout for container publication;
large final writes can take up to 30 minutes. The Region sends
`X-Accel-Buffering: no` on snapshot responses. Neither login credentials nor
special download bearer credentials are placed in download URLs.
