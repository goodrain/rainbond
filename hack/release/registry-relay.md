# Release registry relay

`release-v6.yml` builds images on GitHub-hosted runners and copies their pinned
Docker Hub digests to Aliyun through a dedicated SSH relay. Both architecture
images and the final manifest index use `sync-image-ssh.sh`. Other workflows
continue to use their existing transports. Missing relay settings fail the job;
there is no fallback to uploading image layers from a GitHub runner.

Configure these secrets in the existing `release-v6` GitHub environment:

- `REGISTRY_SYNC_SSH_HOST`
- `REGISTRY_SYNC_SSH_PORT`
- `REGISTRY_SYNC_SSH_USER`
- `REGISTRY_SYNC_SSH_KEY`
- `REGISTRY_SYNC_SSH_KNOWN_HOSTS`

The last value must contain the verified host key entry for the configured host
and port. The client requires strict host verification and key authentication.
Docker Hub authentication comes from the job's existing login step. Aliyun
authentication is encoded locally from its existing environment secrets, without
contacting Aliyun from the GitHub runner. Only Docker Hub and Aliyun entries
travel through encrypted SSH stdin. Neither registry
passwords nor the private SSH key appear in command arguments or logs.

Install `registry_sync_server.py`, `sync-image.sh`, and `retry.sh` in the
root-owned, non-writable `/opt/rainbond-registry-relay` directory. Install
`registry-sync-skopeo.sh` as its `bin/skopeo`. The runtime uses the pinned official
Skopeo container referenced by that script. Its account needs the existing ability
to run that Docker runtime via non-interactive sudo.

The dedicated public key's `authorized_keys` entry must use
`restrict,command="/usr/bin/python3 /opt/rainbond-registry-relay/registry_sync_server.py"`.
It permits only the `rainbond-registry-sync-v1` protocol, pinned Rainbond source
digests, and the corresponding Aliyun repository. Requests cannot supply shell
commands or executable code. All relay code must remain root-owned.

Each request gets a private directory and temporary authentication. The container
runs with the account's UID, a read-only root filesystem, and only that request's
directory mounted writable. Normal completion, timeout, cancellation, or SSH
disconnection stops its processes/container and removes temporary authentication
and image caches. The relay prints safe stage names, elapsed times, retry counts,
and exit codes.

When changing `sync-image.sh` or `retry.sh`, update the trusted relay installation
before running the updated workflow. Client/server script hashes must agree;
`script_mismatch` indicates deployment drift and deliberately stops the transfer.

Run regression checks in a Linux environment with Skopeo and GNU coreutils:

```sh
python3 -m unittest discover -s hack/release -p '*sync*test.py'
python3 -m unittest discover -s hack/release -p retry_test.py
python3 scripts/validate_test_manifest.py --repo-root . --manifest test-manifest.json
```
