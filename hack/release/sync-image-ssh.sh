#!/usr/bin/env bash
# Registry credentials travel only over SSH stdin; image layers stay on the relay.
set -euo pipefail

index_only=false
if [[ "${1:-}" == "--index-only" ]]; then
  index_only=true
  shift
fi
[[ $# == 2 ]] || { echo '::error::Expected source digest and target tag' >&2; exit 2; }
source_image=$1
target_image=$2
for name in REGISTRY_SYNC_SSH_HOST REGISTRY_SYNC_SSH_PORT REGISTRY_SYNC_SSH_USER REGISTRY_SYNC_SSH_KEY REGISTRY_SYNC_SSH_KNOWN_HOSTS; do
  [[ -n "${!name:-}" ]] || { echo "::error::${name} is required for registry relay sync" >&2; exit 2; }
done
[[ "$REGISTRY_SYNC_SSH_HOST" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || { echo '::error::Invalid relay hostname' >&2; exit 2; }
[[ "$REGISTRY_SYNC_SSH_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || { echo '::error::Invalid relay username' >&2; exit 2; }
[[ "$REGISTRY_SYNC_SSH_PORT" =~ ^[0-9]{1,5}$ ]] && (( 10#$REGISTRY_SYNC_SSH_PORT >= 1 && 10#$REGISTRY_SYNC_SSH_PORT <= 65535 )) || { echo '::error::Invalid relay port' >&2; exit 2; }

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
umask 077
transport_dir=$(mktemp -d "${RUNNER_TEMP:?}/registry-ssh.XXXXXX")
transport_pid=
cleanup() {
  local cleanup_status=$?
  trap - EXIT TERM INT HUP
  if [[ -n "$transport_pid" ]]; then
    kill "$transport_pid" 2>/dev/null || true
    for cleanup_check in {1..30}; do
      kill -0 "$transport_pid" 2>/dev/null || break
      sleep 0.1
    done
    kill -KILL "$transport_pid" 2>/dev/null || true
    wait "$transport_pid" 2>/dev/null || true
  fi
  rm -rf "$transport_dir"
  return "$cleanup_status"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP
printf '%s\n' "$REGISTRY_SYNC_SSH_KEY" | tr -d '\r' > "$transport_dir/key"
printf '%s\n' "$REGISTRY_SYNC_SSH_KNOWN_HOSTS" > "$transport_dir/known_hosts"
unset REGISTRY_SYNC_SSH_KEY REGISTRY_SYNC_SSH_KNOWN_HOSTS
registry_username=${REGISTRY_SYNC_ACR_USERNAME:-}
registry_password=${REGISTRY_SYNC_ACR_PASSWORD:-}
unset REGISTRY_SYNC_ACR_USERNAME REGISTRY_SYNC_ACR_PASSWORD

# Defer cancellation until the SSH PID is recorded so it cannot escape cleanup.
pending_signal=0
trap 'pending_signal=143' TERM
trap 'pending_signal=130' INT
trap 'pending_signal=129' HUP
echo "Relaying ${source_image} -> ${target_image} through ${REGISTRY_SYNC_SSH_HOST}"
REGISTRY_SYNC_ACR_USERNAME="$registry_username" REGISTRY_SYNC_ACR_PASSWORD="$registry_password" \
python3 - "$source_image" "$target_image" "$index_only" "$script_dir" <<'PYTHON' | ssh \
  -F /dev/null -T -i "$transport_dir/key" -p "$REGISTRY_SYNC_SSH_PORT" \
  -o BatchMode=yes -o IdentitiesOnly=yes -o PasswordAuthentication=no \
  -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$transport_dir/known_hosts" \
  -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
  -l "$REGISTRY_SYNC_SSH_USER" "$REGISTRY_SYNC_SSH_HOST" rainbond-registry-sync-v1 &
import base64
import hashlib
import json
import os
from pathlib import Path
import sys

try:
    config = Path(os.environ.get('DOCKER_CONFIG', str(Path.home() / '.docker'))) / 'config.json'
    auths = json.loads(config.read_text()).get('auths', {})
    allowed = {'docker.io', 'index.docker.io', 'registry-1.docker.io',
               'https://index.docker.io/v1/', 'registry.cn-hangzhou.aliyuncs.com'}
    selected = {name: {'auth': entry['auth']} for name, entry in auths.items()
                if name in allowed and isinstance(entry, dict) and isinstance(entry.get('auth'), str)}
    username = os.environ.get('REGISTRY_SYNC_ACR_USERNAME', '')
    password = os.environ.get('REGISTRY_SYNC_ACR_PASSWORD', '')
    if username or password:
        if not username or not password:
            raise ValueError('Both Aliyun credentials are required')
        selected['registry.cn-hangzhou.aliyuncs.com'] = {
            'auth': base64.b64encode((username + ':' + password).encode()).decode()}
    if 'registry.cn-hangzhou.aliyuncs.com' not in selected:
        raise ValueError('Aliyun registry authentication is missing')
    root = Path(sys.argv[4])
    request = {
        'protocol': 1,
        'source': sys.argv[1],
        'target': sys.argv[2],
        'index_only': sys.argv[3] == 'true',
        'auths': selected,
        'script_sha256': {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                          for name in ('sync-image.sh', 'retry.sh')},
        'retry_timeout': os.environ.get('RETRY_TIMEOUT', '5m'),
        'upload_timeout': os.environ.get('SYNC_UPLOAD_TIMEOUT', os.environ.get('RETRY_TIMEOUT', '20m')),
    }
    json.dump(request, sys.stdout)
except (OSError, ValueError, TypeError, KeyError):
    print('::error::Unable to prepare registry relay authentication', file=sys.stderr)
    sys.exit(2)
PYTHON
transport_pid=$!
unset registry_username registry_password
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP
(( pending_signal == 0 )) || exit "$pending_signal"
transport_status=0
wait "$transport_pid" || transport_status=$?
transport_pid=
exit "$transport_status"
