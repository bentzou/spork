#!/bin/bash
set -euo pipefail
case "${1:-}:${2:-}" in
    reclaim:--dry-run) export SPORK_READ_ONLY=1 ;;
    reclaim:|sync:*|pin:*|unpin:*) ;;
    *) echo 'usage: just reclaim [--dry-run] | just pin NAME | just unpin NAME' >&2; exit 2 ;;
esac
# shellcheck source=_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"
export ORIGIN_URL TRUNK_BRANCH SPORK_LIVE_COMMANDS
if [[ "$1" == pin || "$1" == unpin ]]; then
    lifecycle "$1" "$2"
    exit
fi

export GIT_TERMINAL_PROMPT=0 GH_PROMPT_DISABLED=1 GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh} -o BatchMode=yes"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
spork_clones > "$tmp/paths"
spork_session_inventory_build "$tmp/sessions"
export SPORK_SESSION_INVENTORY_FILE="$tmp/sessions"
# Warm the watch-list cache once. Lifecycle also does a fresh all-process check.
spork_procs >/dev/null
while IFS= read -r path; do
    path=${path%/}
    info=$(spork_newest_session "$path")
    epoch=${info#*|}
    epoch=${epoch%%|*}
    occupied=0
    proc_attached "$path" && occupied=1
    printf '%s\t%s\t%s\n' "${path##*/}" "${epoch:-0}" "$occupied"
done < "$tmp/paths" > "$tmp/input"
python3 -B "$SPORK_DIR/tools/reclaim.py" "$BASE_DIR" "$(origin_repo_slug)" "$@" < "$tmp/input"
