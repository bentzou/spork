#!/bin/bash
archive_tool() {
    ORIGIN_URL="$ORIGIN_URL" TRUNK_BRANCH="$TRUNK_BRANCH" SPORK_LIVE_COMMANDS="$SPORK_LIVE_COMMANDS" \
        python3 "$SPORK_DIR/tools/archive.py" "$BASE_DIR" "$@"
}

# Also callable by a maintenance worker inside its existing begin_clone lock.
archive_locked() {
    local name=$1 reason=$2 path="$BASE_DIR/$1" info agent file id="" title=""
    info=$(spork_newest_session "$path") || return 1
    agent=${info%%|*}
    if [[ -n "$agent" ]]; then
        file=$(agent_newest_session_file "$agent" "$path") || return 1
        id=$(agent_session_id "$agent" "$file") || return 1
        title=$(agent_session_title "$agent" "$file") || return 1
        [[ -n "$id" ]] || return 1
    fi
    archive_tool save "$name" "$CLONE_KEY" "$reason" "$agent" "$id" "$title"
}

archive_matches_locked() {
    archive_tool match "$1" "$CLONE_KEY" "$2"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    set -euo pipefail
    # shellcheck source=_lib.sh
    . "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"
    case "$1" in
        archive) begin_clone "$2" archiving; archive_locked "$2" "${3:-manual}" ;;
        archived) archive_tool list ;;
        restore)
            set -- "$2"
            while IFS= read -r path; do set -- "$@" "$(basename "$path")"; done < <(spork_clones)
            archive_tool restore "$@" ;;
        *) exit 2 ;;
    esac
fi
