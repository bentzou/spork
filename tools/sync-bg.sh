#!/bin/bash
# sync-bg.sh — background worker spawned after `just sync` prints status.
#
# Flow:
#   1. Lock (kernel lock). Exit silently if another sync is running.
#   2. Fetch the shared bare mirror once (single network download).
#   3. In parallel, for each clone with a 'mirror' remote configured:
#        - git fetch mirror (local; updates origin/* tracking refs)
#        - run the shared reclaim pass after fanout
#   4. Wait, log a `done` line.
#
# Output goes to $LOG_FILE (truncated per run).

set -uo pipefail
# shellcheck source=_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

# This worker is spawned detached from the terminal, but ssh reads passphrase
# prompts from /dev/tty directly — so a missing/locked key would hang the fetch
# invisibly instead of failing. BatchMode=yes makes ssh fail fast; the error is
# then captured and logged like any other fetch failure.
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh} -o BatchMode=yes"

exec 8>>"$RUNTIME_DIR/sync.flock" || exit 1
lifecycle global || exit 0

: > "$LOG_FILE"
start_epoch=$(date +%s)
printf '== sync started %s ==\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_FILE"

# Recover tunnel-only occupancy even if mirror setup or the network is unavailable.
bash "$SPORK_DIR/tools/recover-tunnels.sh" >> "$LOG_FILE" 2>&1

# Keep this pass's result even if a manual run later replaces last-reclaim.
fetched=()
failed=()
maintenance=""
run_maintenance() {
    local report
    if report=$("$SPORK_DIR/tools/reclaim.sh" "$@" 2>> "$LOG_FILE"); then
        printf '%s\n' "$report" >> "$LOG_FILE"
        maintenance=${report%%$'\n'*}
        maintenance=${maintenance#reclaim: }
    else
        failed+=(reclaim)
    fi
}

finish_sync() {
    local end_epoch duration fetched_csv failed_csv summary
    end_epoch=$(date +%s)
    duration=$(( end_epoch - start_epoch ))
    printf '== done in %ss ==\n' "$duration" >> "$LOG_FILE"
    summary="$RUNTIME_DIR/last-sync"
    fetched_csv=$(IFS=,; printf '%s' "${fetched[*]:-}")
    failed_csv=$(IFS=,; printf '%s' "${failed[*]:-}")
    printf '%s %s pulled= fetched=%s failed=%s %s\n' \
        "$end_epoch" "$duration" "$fetched_csv" "$failed_csv" "$maintenance" > "$summary.tmp.$$" &&
        mv "$summary.tmp.$$" "$summary"
}

if [[ ! -d "$MIRROR_DIR" ]]; then
    echo "mirror not found at $MIRROR_DIR — run \`just sync-setup\` first" >> "$LOG_FILE"
    run_maintenance reclaim
    finish_sync
    exit 0
fi

if [[ "$(git -C "$MIRROR_DIR" config --get-all remote.origin.url)" != "$ORIGIN_URL" ]]; then
    echo "mirror: wrong or unavailable origin" >> "$LOG_FILE"
    failed+=(mirror)
    finish_sync
    exit 1
fi

# Step 1: single network fetch.
mirror_start=$(date +%s)
mirror_fresh=0
if mirror_out=$(git -C "$MIRROR_DIR" fetch --prune --quiet 2>&1); then
    mirror_fresh=1
    printf 'mirror: fetched in %ss\n' "$(( $(date +%s) - mirror_start ))" >> "$LOG_FILE"
else
    printf 'mirror: failed: %s\n' "$(echo "$mirror_out" | head -1)" >> "$LOG_FILE"
fi

# Step 1.5: refresh the branch->PR cache for status's PR column, in the
# background alongside the fanout — it's a network call (gh) and strictly
# best-effort (pr-map.sh always exits 0, logging why when it can't run).
"$SPORK_DIR/tools/pr-map.sh" >> "$LOG_FILE" 2>&1 &

# Step 2: parallel local fanout.
paths=()
while IFS= read -r line; do paths+=("$line"); done < <(spork_clones)

# Fetch from the mirror, repairing stale loose remote-tracking refs that point
# at GC'd objects (typical after a PR is merged + branch deleted on origin).
# Such refs cause `git fetch` to abort with `fatal: bad object refs/remotes/origin/<X>`
# before prune can clean them up. We parse the offending ref from stderr,
# `update-ref -d` it, and retry — capped to avoid pathological loops.
#
# Output format on stdout (single line): "<repaired_count>|<final_message>"
# Return 0 on eventual fetch success, 1 on persistent failure.
fetch_with_repair() {
    local path="$1" attempt fetch_err bad_ref repaired=0
    for ((attempt=0; attempt<6; attempt++)); do
        lifecycle fetch "$name" "$CLONE_KEY" mirror || { printf '%d|unavailable' "$repaired"; return 1; }
        if fetch_err=$(git -C "$path" fetch mirror --prune --no-prune-tags --no-tags --quiet 2>&1); then
            printf '%d|%s' "$repaired" "$fetch_err"
            return 0
        fi
        bad_ref=$(printf '%s\n' "$fetch_err" | sed -n 's|^fatal: bad object \(refs/remotes/origin/.*\)$|\1|p' | head -1)
        if [[ -z "$bad_ref" ]] || ! lifecycle fetch "$name" "$CLONE_KEY" mirror || ! git -C "$path" update-ref -d "$bad_ref" 2>/dev/null; then
            printf '%d|%s' "$repaired" "$fetch_err"
            return 1
        fi
        repaired=$((repaired + 1))
    done
    printf '%d|%s' "$repaired" "$fetch_err"
    return 1
}

sync_one() {
    local path="$1"
    local name; name=$(basename "$path")
    local repair_note='' repaired fetch_msg fetch_out

    if ! git -C "$path" config --get remote.mirror.url >/dev/null 2>&1; then
        printf '%s: skipped (no mirror remote — run sync-setup)\n' "$name"
        return
    fi

    if ! begin_clone "$name" syncing || clone_occupied "$path"; then
        printf '%s: skipped (busy)\n' "$name"
        return
    fi
    if fetch_out=$(fetch_with_repair "$path"); then
        repaired="${fetch_out%%|*}"
    else
        repaired="${fetch_out%%|*}"
        fetch_msg="${fetch_out#*|}"
        if [[ "$fetch_msg" == unavailable ]]; then
            printf '%s: skipped (unavailable)\n' "$name"
            return
        fi
        printf '%s: failed: fetch mirror: %s\n' "$name" "$(echo "$fetch_msg" | head -1)"
        return
    fi
    if (( repaired > 0 )); then
        repair_note=$(printf ' (repaired %d stale ref(s))' "$repaired")
    fi

    printf '%s: fetched only%s\n' "$name" "$repair_note"
}

pids=()
tmp_dir=$(mktemp -d)
i=0
for path in "${paths[@]}"; do
    out_file="$tmp_dir/$i"
    sync_one "$path" > "$out_file" 2>>"$LOG_FILE" &
    pids+=("$!")
    i=$((i + 1))
done

for pid in "${pids[@]}"; do
    wait "$pid" 2>/dev/null || true
done

# A failed clone fetch cannot authorize reuse via an old tracking ref.
: > "$tmp_dir/fresh"
for ((j = 0; j < i; j++)); do
    line=$(cat "$tmp_dir/$j")
    printf '%s\n' "$line" >> "$LOG_FILE"
    name="${line%%:*}"
    rest="${line#*: }"
    case "$rest" in
        "fetched only"*)   fetched+=("$name"); printf '%s\n' "$name" >> "$tmp_dir/fresh" ;;
        "failed"*)         failed+=("$name") ;;
        *) ;;  # skipped or unrecognized — not bucketed
    esac
done
if (( mirror_fresh )); then
    run_maintenance sync "$tmp_dir/fresh"
else
    failed+=(mirror)
    echo "reclaim skipped (remote refresh failed)" >> "$LOG_FILE"
fi

rm -rf "$tmp_dir"
finish_sync
