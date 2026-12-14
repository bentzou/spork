#!/bin/bash
# claim-one.sh — atomically claim a NAMED clone for an owner and print its path.
#
# Usage: claim-one.sh <clone-name> [OWNER_PID] [AGENT]
#
# The targeted counterpart to claim.sh: where claim.sh grabs the first *ready*
# clone, this claims a specific one regardless of its git state — you're
# deliberately returning to it (e.g. to resume a session in the clone it lives
# in, which may be on a feature branch or dirty). It still requires an
# unoccupied, unpinned pool clone.
#
# OWNER_PID is the process whose liveness keeps the claim held — pass the shell
# that runs for the life of the work. Defaults to the caller's parent. Release
# with release.sh on normal exit; a dead owner's claim self-frees.
#
# Exits 2 on usage error, 1 if the clone doesn't exist or is held by another
# live session.

set -uo pipefail
# shellcheck source=_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

[[ $# -ge 1 && -n "${1:-}" ]] || { echo "usage: claim-one.sh <clone-name> [OWNER_PID] [AGENT]" >&2; exit 2; }

name=$(basename "${1%/}")
owner="${2:-$PPID}"
agent="${3:-claude}"
agent_valid "$agent" || { echo "Unknown agent '$agent' (expected one of: $SPORK_AGENTS)." >&2; exit 2; }
path="$BASE_DIR/$name"

[[ -d "$path" ]] || { echo "No such clone: $name (try \`just status\`)." >&2; exit 1; }

if try_claim "$name" "$owner" "$agent"; then
    printf '%s\n' "$path"
    exit 0
fi
echo "$name is in use or unavailable. Check \`just status\` before retrying." >&2
exit 1
