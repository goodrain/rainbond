#!/usr/bin/env bash
set -euo pipefail

# Only remove unused preinstalled SDKs from GitHub's disposable standard VMs.
# Never apply this cleanup to a developer or self-hosted machine.
if [ "${RUNNER_ENVIRONMENT:-}" = github-hosted ]; then
  sudo rm -rf /usr/share/dotnet /usr/local/lib/android /opt/ghc /usr/local/share/boost /opt/hostedtoolcache/CodeQL
  sudo apt-get clean
fi
df -h "$RUNNER_TEMP"
