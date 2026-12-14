#!/bin/bash
# Read-only reclaim preflight. A result never authorizes later mutation.
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"
[[ $# == 2 && "$2" =~ ^[0-9]+$ ]] || { echo "usage: policy.sh NAME MIN_IDLE_SECONDS" >&2; exit 2; }
session=$(spork_newest_session "$BASE_DIR/$1") || exit 1
epoch=${session#*|}
epoch=${epoch%%|*}
lifecycle policy "$1" "${epoch:-0}" "$2"
