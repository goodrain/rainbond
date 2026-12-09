#!/usr/bin/env bash
# Run a pinned modern Skopeo on the relay without exposing the host filesystem.
set -euo pipefail

image=quay.io/skopeo/stable@sha256:2681eccb8b02c495b013c2669cbf7f41d5c0b0b0e644e7c69bd3ea9bcb20641f
runtime=${RUNNER_TEMP:-}
reject_runtime() {
  echo '::error::RUNNER_TEMP must be an existing canonical dedicated directory' >&2
  exit 2
}
[[ "$runtime" == /* && -d "$runtime" && ! -L "$runtime" && "$runtime" != *:* && "$runtime" != *$'\n'* ]] || reject_runtime
[[ -n "${runtime%/*}" && "$(cd -- "$runtime" && pwd -P)" == "$runtime" ]] || reject_runtime
case "$runtime" in
  /|/tmp|/private/tmp|/var/tmp|/run|/var/run|/dev|/proc|/sys|/etc|/usr|/var|/private/var|/home|/Users|/root)
    reject_runtime ;;
esac
# The forced SSH command deliberately sets HOME to its private RUNNER_TEMP.
# Resolve the account's real home so that synthetic HOME remains usable.
if command -v getent >/dev/null 2>&1; then
  account_home=$(getent passwd "$(id -u)" | cut -d: -f6)
else
  account_home=${HOME:-}
fi
[[ "$runtime" != "$account_home" ]] || reject_runtime

cid_dir=$(mktemp -d "$runtime/skopeo-container.XXXXXXXXXX")
cidfile=$cid_dir/container.cid
container_name="rainbond-registry-sync-${cid_dir##*/}-$$"
client_pid=
client_running() {
  local running
  for running in $(jobs -pr); do
    [[ "$running" == "$1" ]] && return 0
  done
  return 1
}
cleanup() {
  local status=$?
  trap - EXIT HUP INT TERM
  if [[ -n "$client_pid" ]]; then
    kill "$client_pid" 2>/dev/null || true
    # Docker may still be creating the container when cancellation arrives.
    # Stop the client before removing the preassigned name, without waiting
    # indefinitely for a client which ignores TERM or proxies it to a container.
    local attempt
    for attempt in {1..10}; do
      client_running "$client_pid" || break
      sleep 0.025
    done
    kill -KILL "$client_pid" 2>/dev/null || true
    if ! client_running "$client_pid"; then
      wait "$client_pid" 2>/dev/null || true
    fi
  fi
  # ContainerCreate happens before Docker writes its CID. The private random
  # name is available even in that window and belongs only to this invocation.
  # Bound cleanup to fit inside the forced SSH command's TERM grace period.
  timeout --kill-after=0.25s 1.5s sudo -n docker rm -f "$container_name" >/dev/null 2>&1 || true
  if [[ -n "$client_pid" ]] && ! client_running "$client_pid"; then
    wait "$client_pid" 2>/dev/null || true
  fi
  rm -f -- "$cidfile"
  rmdir -- "$cid_dir" 2>/dev/null || true
  return "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Defer cancellation until the Docker PID is recorded, then honor it before wait.
# Otherwise a signal between spawn and client_pid=$! could let creation outlive cleanup.
pending_signal=0
trap 'pending_signal=129' HUP
trap 'pending_signal=130' INT
trap 'pending_signal=143' TERM
# Waiting on a background client lets Bash handle SSH/timeout signals promptly.
sudo -n docker run --rm --network host --user "$(id -u):$(id -g)" \
  --cap-drop ALL --security-opt no-new-privileges --read-only \
  --env "HOME=$runtime" --env "TMPDIR=$runtime" \
  --volume "$runtime:$runtime:rw" --name "$container_name" --cidfile "$cidfile" "$image" "$@" &
client_pid=$!
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
(( pending_signal == 0 )) || exit "$pending_signal"
status=0
wait "$client_pid" || status=$?
client_pid=
exit "$status"
