#!/bin/bash
# pr-map.sh — refresh the branch -> PR cache behind status's PR column and
# merged verdict.
#
# Cache open PRs and resolve the latest PR for remaining checked-out branches
# using reclaim's lookup, including closed PRs and their 24-hour clock.
# Fields: branch, number, state, headRefOid, optional closedAt (tab-separated).
# Failed bulk queries keep the previous map. Individual probes are best effort.

set -uo pipefail
# shellcheck source=_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

slug=$(origin_repo_slug)
if [[ -z "$slug" ]]; then
    echo "pr-map: skipped (ORIGIN_URL is not a GitHub remote)"
    exit 0
fi
if ! command -v gh >/dev/null 2>&1; then
    echo "pr-map: skipped (gh not installed)"
    exit 0
fi

if ! open_rows=$(gh pr list --repo "$slug" --limit 500 \
        --json number,headRefName,headRefOid \
        --jq '.[] | .headRefName + "\t" + (.number|tostring) + "\topen\t" + .headRefOid' 2>&1); then
    echo "pr-map: failed ($(echo "$open_rows" | head -1)) — keeping previous map"
    exit 0
fi

# Pool branches worth a PR probe: checked out somewhere, not trunk, not
# detached, not already open. Deduped — two clones on one branch is one probe.
declare -a candidates=()
while IFS= read -r path; do
    branch=$(git -C "$path" rev-parse --abbrev-ref HEAD 2>/dev/null) || continue
    [[ -z "$branch" || "$branch" == "HEAD" || "$branch" == "$TRUNK_BRANCH" ]] && continue
    case "$open_rows" in "$branch	"*|*$'\n'"$branch	"*) continue ;; esac
    for seen in ${candidates[@]+"${candidates[@]}"}; do
        [[ "$seen" == "$branch" ]] && continue 2
    done
    candidates+=("$branch")
done < <(spork_clones)

{
    [[ -n "$open_rows" ]] && printf '%s\n' "$open_rows"
    python3 -B "$SPORK_DIR/tools/pr_lookup.py" "$slug" ${candidates[@]+"${candidates[@]}"}
} > "$RUNTIME_DIR/pr-map.tmp"
mv "$RUNTIME_DIR/pr-map.tmp" "$RUNTIME_DIR/pr-map"
awk -F '\t' '{ count[$3]++ }
    END { printf "pr-map: %d open PR(s), %d merged, %d closed\n", count["open"], count["merged"], count["closed"] }' "$RUNTIME_DIR/pr-map"
