#!/bin/bash
# clean.sh — return a clone to an `open` state: latest trunk, clean tree.
#
# Usage: clean.sh <clone-name> [--full] [--force]
#
# Checks out TRUNK_BRANCH, hard-resets it to origin's tracking ref (the
# freshest ref the mirror knows — no network, `just sync` owns freshness),
# and removes untracked files. Local branches are left strictly alone: their
# refs keep whatever work they hold, parked in the background. Refuses to
# touch a clone someone is in (live claim or detected claude/terminal), and
# closes dedicated gcloud SQL tunnel terminals after the loss guard passes.
# Requires python3 for conservative tunnel process-group detection. It
# refuses to discard a dirty tree unless --force. When already on trunk,
# origin is authoritative, including when local trunk has diverged.
#
# --full   also wipes ignored files (git clean -x: node_modules, build
#          caches, local envs) and reruns POST_CLONE to rebuild them.
# --force  proceeds through the loss guard. The trunk reset stays
#          reflog-recoverable for a while; removed untracked files do not.
#
# Exits 2 on usage error, 1 on refusal (unknown/broken/occupied/would lose
# work) or failure.

set -uo pipefail
# shellcheck source=_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

usage() { echo "usage: clean.sh <clone-name> [--full] [--force]" >&2; exit 2; }

name="" full=0 force=0
for arg in "$@"; do
    case "$arg" in
        --full)  full=1 ;;
        --force) force=1 ;;
        -*)      usage ;;
        *)       [[ -n "$name" ]] && usage
                 name=$(basename "${arg%/}") ;;
    esac
done
[[ -n "$name" ]] || usage

path="$BASE_DIR/$name"
url=$(git -C "$path" config --get remote.origin.url 2>/dev/null || echo "")
if [[ ! -d "$path" || "$url" != "$ORIGIN_URL" ]]; then
    echo "No such clone: $name (try \`just status\`)." >&2
    exit 1
fi

begin_clone "$name" cleaning || exit 1

# Keep one gate for every destructive Git step. Scope this wrapper to clean
# itself so POST_CLONE and any commands it starts get ordinary Git behavior.
git() {
    [[ "$1" == -C && "$2" == "$path" ]] || exit 1
    case "$3" in
        status|rev-parse|rev-list|symbolic-ref) ;;
        checkout|reset|clean)
            lifecycle clean "$name" "$CLONE_KEY" "$force" "$3" "$base" "$target" || exit 1
            ;;
        *) echo "Unexpected Git command during clean: $3" >&2; exit 1 ;;
    esac
    command git --no-optional-locks "$@"
}

# A repo that can't even report status can't be surgically cleaned.
if ! git -C "$path" status --porcelain >/dev/null 2>&1; then
    echo "$name is broken — git can't read it, so cleaning can't fix it." >&2
    echo "Remove the directory and run \`just clone\` for a fresh clone." >&2
    exit 1
fi

if claim_live "$name"; then
    echo "$name is in use — a session or terminal is attached to it. Exit that" >&2
    echo "first (\`just status\` shows who's where)." >&2
    exit 1
fi

# Resolve local trunk explicitly. Never let checkout guess a remote branch.
if ! git -C "$path" rev-parse --verify --quiet "refs/heads/$TRUNK_BRANCH^{commit}" >/dev/null; then
    echo "Could not switch $name to $TRUNK_BRANCH. Check the local trunk branch. $name is unchanged." >&2
    exit 1
fi

# Reset target: origin's tracking ref when the clone has one, else the local
# trunk tip (a clone that's never fetched still comes back to a clean tree).
base="refs/heads/$TRUNK_BRANCH"
if git -C "$path" rev-parse -q --verify "refs/remotes/origin/$TRUNK_BRANCH" >/dev/null 2>&1; then
    base="refs/remotes/origin/$TRUNK_BRANCH"
fi

target=$(git -C "$path" rev-parse --verify "$base^{commit}") || exit 1

# Loss guard: preserve uncommitted work. On trunk, remote wins over local
# commits. From another branch, retain the unpushed-trunk guard because that
# trunk work isn't the checkout the user asked to clean. Feature refs survive.
losses=()
dirty_count=$(git -C "$path" status --porcelain | wc -l | tr -d ' ')
(( dirty_count > 0 )) && losses+=("$dirty_count uncommitted change(s)")
branch=$(git -C "$path" symbolic-ref --short -q HEAD || true)
if [[ "$base" == refs/remotes/* && "$branch" != "$TRUNK_BRANCH" ]]; then
    ahead=$(git -C "$path" rev-list --count "$base..refs/heads/$TRUNK_BRANCH" 2>/dev/null || echo 0)
    (( ahead > 0 )) && losses+=("$ahead unpushed commit(s) on $TRUNK_BRANCH")
fi

if (( ${#losses[@]} > 0 && force == 0 )); then
    echo "$name has work a clean would discard:" >&2
    for l in "${losses[@]}"; do echo "  - $l" >&2; done
    echo "Re-run with --force to discard it." >&2
    exit 1
fi

tunnel_output=$(python3 "$SPORK_DIR/tools/close-tunnels.py" "$path") || exit 1
# The tunnel shell may have appeared in an earlier cached process sweep.
if [[ -n "$tunnel_output" ]]; then
    printf '%s\n' "$tunnel_output"
    unset SPORK_PROC_SWEEP_LOADED SPORK_PROC_SWEEP
fi
if clone_occupied "$path"; then
    echo "$name is in use — a session or terminal is attached to it. Exit that" >&2
    echo "first (\`just status\` shows who's where)." >&2
    exit 1
fi

git -C "$path" checkout -qf "$TRUNK_BRANCH" || exit 1
git -C "$path" reset -q --hard "$base" || exit 1
if (( full )); then
    git -C "$path" clean -fdqx
else
    git -C "$path" clean -fdq
fi

clean_result=$?
unset -f git
(( clean_result == 0 )) || exit 1

if (( full )) && [[ -n "${POST_CLONE:-}" ]]; then
    echo "Running POST_CLONE: $POST_CLONE"
    ( cd "$path" && eval "$POST_CLONE" ) || {
        echo "POST_CLONE failed in $name — fix the cause and re-run it there." >&2
        exit 1
    }
fi

echo "Cleaned $name → $TRUNK_BRANCH @ $(git -C "$path" rev-parse --short HEAD)"
