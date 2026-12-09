#!/bin/bash
# Run from the registered one-job runner directory, using sudo from its owner.
# Only the listener and its processes see the generic hostname.
set -euo pipefail

test "$(id -u)" = 0
test -n "${SUDO_USER:-}" && test "$SUDO_USER" != root
test -x ./run.sh
registration=$(python3 -c 'import json; print(json.load(open(".runner", encoding="utf-8-sig"))["agentName"])')
test "$registration" = ariadne-qualification
exec unshare --uts -- bash -c '
  hostname ariadne-qualification
  account=$1
  shift
  exec runuser -u "$account" -- env "$@" ./run.sh
' bash "$SUDO_USER" \
  "ARIADNE_CI_LEGACY_MODEL=${ARIADNE_CI_LEGACY_MODEL:-}" \
  "ARIADNE_CI_LOCK_FILE=${ARIADNE_CI_LOCK_FILE:-}"
