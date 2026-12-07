#!/bin/sh
set -eu
bundle_root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$bundle_root"
./verify-cnb --bundle "$bundle_root"
case "${1:-verify}" in
  verify) ;;
  install) ./verify-cnb --check-config "$bundle_root" "${2:-cluster.yaml}"; exec ./roi up --mode offline --config "${2:-cluster.yaml}" ;;
  sourcebuild) ./verify-cnb --check-config "$bundle_root" "${2:-cluster.yaml}"; exec ./roi addon sourcebuild --config "${2:-cluster.yaml}" ;;
  *) echo 'usage: test-install.sh verify | install [cluster.yaml] | sourcebuild [cluster.yaml]' >&2; exit 2 ;;
esac
