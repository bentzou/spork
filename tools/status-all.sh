#!/bin/bash
# status-all.sh — one-line status per clone in this spork workspace. Git
# worktrees beside a clone get their own row under the parent's name, with the
# worktree folder shown after the branch: `feature (p1-side)`.
#
# Read-only: uses local ref state. Run `just fetch` (or `just sync`) first
# if you want fresh ahead/behind counts against origin.

set -uo pipefail
# shellcheck source=_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

# format_relative lives in _lib.sh (shared with log-all.sh).

# Longest SESSION title rendered before truncation with an ellipsis. The column
# is last, so this only bounds row length — it never affects other columns.
SESSION_MAX=56

status_for() {
    local path="$1"
    local branch="?" oid="" ahead=0 behind=0 dirty_count=0 state line porcelain

    # One `git status --porcelain=v2 --branch` answers everything the verdict
    # needs — branch, ahead/behind vs a configured upstream, and the dirty
    # list — in a single fork (it used to take four). It exits non-zero when
    # the repo can't read its objects (bad alternates, missing HEAD object,
    # corrupted store): surface that as `broken` rather than silently
    # reporting clean.
    if ! porcelain=$(git -C "$path" status --porcelain=v2 --branch 2>/dev/null); then
        echo "?|broken"
        return
    fi
    # Header lines start with '#'; every other non-empty line is one
    # changed/untracked entry. `branch.ab +A -B` appears only when an
    # upstream is configured — absent means nothing to compare, i.e. in sync.
    while IFS= read -r line; do
        case "$line" in
            "# branch.oid "*)  oid="${line#\# branch.oid }" ;;
            "# branch.head "*) branch="${line#\# branch.head }" ;;
            "# branch.ab "*)   line="${line#\# branch.ab }"
                               ahead="${line%% *}";  ahead="${ahead#+}"
                               behind="${line##* }"; behind="${behind#-}" ;;
            "#"*) ;;
            ?*)   (( dirty_count++ )) ;;
        esac
    done <<<"$porcelain"
    [[ "$branch" == "(detached)" ]] && branch="HEAD"

    # STATE answers one question: can I pick this clone up right now, and if
    # not, why? One verdict with a clear precedence:
    #   broken  — git can't read the repo (returned above; trumps everything)
    #   in use  — someone is in it (overlaid by the parent at render time,
    #             where the process sweep has finished; overrides git state)
    #   merged  — the branch's PR landed and the local tip IS the commit
    #             GitHub merged (clean tree): nothing here exists only here,
    #             so `just clean` reclaims it safely
    #   parked  — human work blocks a clean pickup: off trunk and/or dirty
    #             tree (parked on trunk implies the latter)
    #   pull/push — on trunk, clean, but behind/ahead of upstream
    #   open    — trunk, clean, in sync, nobody in it → what `jc` hands you
    #
    # The merged verdict compares the tip to the merged PR's headRefOid (from
    # the sync-time cache) rather than asking git about ancestry — squash
    # merges never make the branch an ancestor of trunk, and a reused branch
    # with new commits moves the tip off the oid. Either way the comparison
    # only says merged when the branch is exactly what GitHub absorbed.
    if [[ "$branch" != "$TRUNK_BRANCH" ]] || (( dirty_count > 0 )); then
        state="parked"
        if [[ "$branch" != "$TRUNK_BRANCH" && -n "$oid" ]] && (( dirty_count == 0 )); then
            local pr_rest
            pr_rest=$(pr_info_for_branch "$branch"); pr_rest="${pr_rest#*|}"
            [[ "$pr_rest" == "merged|$oid" ]] && state="merged"
        fi
    elif (( behind > 0 )); then
        state="pull"
    elif (( ahead > 0 )); then
        state="push"
    else
        state="open"
    fi

    echo "${branch}|${state}"
}

paths=()
while IFS= read -r line; do paths+=("$line"); done < <(spork_checkouts)

if (( ${#paths[@]} == 0 )); then
    echo "No clones of $ORIGIN_URL found under $BASE_DIR." >&2
    exit 0
fi

# Compute every cell up front so column widths align. BRANCH is the trailing,
# free-text-safe column (no spaces), so it needs no width; every column before
# it is padded.
repo_width=3     # min for "REP" header
session_width=7  # min for "SESSION" header
state_width=5    # min for "STATE" header
age_width=3      # min for "AGE" header
pr_width=2       # min for "PR" header
now=$(date +%s)

# Clone probes are independent and dominated by syscalls, so run them in
# parallel. A worker checks git first and only scans session history when that
# row is non-open; open rows intentionally hide AGE/AGENT/SESSION. This keeps
# git and useful session work overlapped without scanning histories whose
# results would immediately be discarded.
emit_clone() {
    # Five newline-delimited fields: branch, state, agent, epoch, title.
    local path="$1" info state session_info session_rest
    info=$(status_for "$path")
    state="${info#*|}"
    if [[ "$state" == "open" ]]; then
        session_info="||"
    else
        session_info=$(spork_newest_session "$path")
    fi
    session_rest="${session_info#*|}"
    printf '%s\n%s\n%s\n%s\n%s\n' \
        "${info%%|*}" "$state" "${session_info%%|*}" \
        "${session_rest%%|*}" "${session_rest#*|}"
}

tmp=$(mktemp -d "${TMPDIR:-/tmp}/spork-status.XXXXXX")
trap 'rm -rf "$tmp"' EXIT

# Session discovery is command-scoped: in particular, Codex's global session
# tree is walked once here rather than once in every per-clone worker.
spork_session_inventory_build "$tmp/sessions" "${paths[@]}"
export SPORK_SESSION_INVENTORY_FILE="$tmp/sessions"

# The process sweep (pgrep+lsof) runs as one more background job alongside
# the per-clone workers — occupancy isn't needed until render time, so its
# latency hides under theirs. spork_procs just prints the cached sweep when
# a caller (or test) pre-loaded one.
spork_procs >"$tmp/procs" &

for i in "${!paths[@]}"; do
    emit_clone "${paths[$i]}" >"$tmp/$i" &
done
wait

# Adopt the sweep for the occupancy checks below (read by the sourced
# spork_procs; shellcheck can't see through the indirection).
# shellcheck disable=SC2034
SPORK_PROC_SWEEP=$(cat "$tmp/procs")
# shellcheck disable=SC2034
SPORK_PROC_SWEEP_LOADED=1

# Overlay occupancy after the process sweep. A live claim/process can turn an
# otherwise-open git row into in-use; those rare rows need the session probe
# their worker skipped, so launch just those as a small fallback batch.
#
# SESSION/AGE on an occupied row must describe the occupant's own session, not
# merely the clone's newest transcript: a freshly launched agent may not have
# written one yet (agents persist transcripts on the first message), so the
# newest transcript can be a finished session — of a different agent or a
# previous run of the same one. The claim's epoch settles it: the claim is
# taken right before the agent launches, so only post-claim activity is the
# occupant's (spork_occupant_session). Process-only occupancy has no claim
# time, so it degrades to scoping by the observed agent alone.
declare -a branch_probes=() state_probes=() agent_probes=() epoch_probes=() session_probes=() live_agent_probes=()
for i in "${!paths[@]}"; do
    { IFS= read -r branch; IFS= read -r state; IFS= read -r agent; IFS= read -r last_epoch; IFS= read -r session; } < "$tmp/$i"
    was_open=0
    [[ "$state" == "open" ]] && was_open=1
    live_agent="" claim_ts=""
    if [[ "$state" != "broken" ]] && clone_occupied "${paths[$i]}"; then
        state="in use"
        clone_name=$(basename "${paths[$i]}")
        # The claim only speaks for the occupant while its owner lives — a
        # stale claim beside a live process describes whoever left, not
        # whoever's there now.
        if claim_live "$clone_name"; then
            live_agent=$(claim_agent "$clone_name")
            claim_ts=$(claim_epoch "$clone_name")
        fi
        if [[ -z "$live_agent" ]]; then
            for candidate in $SPORK_AGENTS; do
                proc_attached "${paths[$i]}" "$candidate" && { live_agent="$candidate"; break; }
            done
        fi
    fi
    branch_probes+=("$branch")
    state_probes+=("$state")
    agent_probes+=("$agent")
    epoch_probes+=("$last_epoch")
    session_probes+=("$session")
    live_agent_probes+=("$live_agent")
    if [[ "$state" == "in use" ]]; then
        if [[ -n "$claim_ts" || ( -n "$live_agent" && "$live_agent" != "$agent" ) ]]; then
            spork_occupant_session "${paths[$i]}" "$live_agent" "$claim_ts" \
                >"$tmp/$i.late-session" &
        elif (( was_open )); then
            # Occupied by an unidentified process and the worker skipped its
            # probe: fall back to the clone's newest session, unattributed.
            spork_newest_session "${paths[$i]}" >"$tmp/$i.late-session" &
        fi
    fi
done
wait

agent_width=5    # min for "AGENT" header
declare -a name_cells=() branch_cells=() branch_label_cells=() worktree_cells=() state_cells=() agent_cells=() age_cells=() last_epoch_cells=() session_cells=() pr_cells=()
for i in "${!paths[@]}"; do
    name=$(basename "${paths[$i]}")
    branch="${branch_probes[$i]}"
    # A worktree row answers to its parent clone in REP; the worktree's own
    # folder rides along in BRANCH, so REP only ever names pool clones.
    worktree=""
    if parent=$(worktree_parent "${paths[$i]}"); then
        worktree="$name"
        name=$(basename "$parent")
    fi
    state="${state_probes[$i]}"
    agent="${agent_probes[$i]}"
    last_epoch="${epoch_probes[$i]}"
    session="${session_probes[$i]}"
    if [[ -f "$tmp/$i.late-session" ]]; then
        session_info=$(<"$tmp/$i.late-session")
        agent="${session_info%%|*}"
        session_rest="${session_info#*|}"
        last_epoch="${session_rest%%|*}"
        session="${session_rest#*|}"
    fi
    [[ -n "${live_agent_probes[$i]}" ]] && agent="${live_agent_probes[$i]}"

    # AGE = time since you last interacted with the clone's newest session
    # (its jsonl's last write). The active-row sort below uses the same
    # epoch, so the table reads top-down from freshest to coldest.
    if [[ -n "$last_epoch" ]]; then
        age="$(format_relative $(( now - last_epoch )))"
    else
        age="—"
    fi

    # Open clones are the "what can I grab" answer: their last-touched time and
    # session title aren't decision-relevant, so blank both (BRANCH still shows
    # trunk). Active clones get AGE's "—" placeholder when untitled, and titles
    # are capped at SESSION_MAX.
    if [[ "$state" == "open" ]]; then
        age=""
        agent=""
        session=""
    else
        [[ -n "$agent" ]] && agent=$(agent_label "$agent")
        [[ -z "$session" ]] && session="—"
        (( ${#session} > SESSION_MAX )) && session="${session:0:SESSION_MAX-1}…"
    fi

    # The branch's PR, from the sync-time gh cache or the pr-<n> naming
    # convention (see pr_info_for_branch). Branches without one stay blank.
    # A merged PR carries the ⅄ suffix (turned Y — two lines joining into
    # one, GitHub's merge shape): the *fact* that the PR landed, shown even
    # when new commits keep the row parked. STATE carries the verdict.
    pr=""
    pr_info=$(pr_info_for_branch "$branch")
    if [[ -n "$pr_info" ]]; then
        pr="#${pr_info%%|*}"
        pr_rest="${pr_info#*|}"
        [[ "${pr_rest%%|*}" == "merged" ]] && pr+="⅄"
    fi

    name_cells+=("$name")
    branch_cells+=("$branch")
    branch_label_cells+=("${branch}${worktree:+ ($worktree)}")
    worktree_cells+=("$worktree")
    state_cells+=("$state")
    agent_cells+=("$agent")
    age_cells+=("$age")
    last_epoch_cells+=("$last_epoch")
    session_cells+=("$session")
    pr_cells+=("$pr")

    (( ${#name}    > repo_width ))    && repo_width=${#name}
    (( ${#session} > session_width )) && session_width=${#session}
    (( ${#state}   > state_width ))   && state_width=${#state}
    (( ${#agent}   > agent_width ))   && agent_width=${#agent}
    (( ${#age}     > age_width ))      && age_width=${#age}
    (( ${#pr}      > pr_width ))       && pr_width=${#pr}
done

# Dim the header row on a tty so the data rows carry the visual weight
# (matching the dim sync footer). Escapes wrap the whole line, so the
# padded widths are unaffected; non-tty output stays plain.
c_head='' c_head_reset=''
if [[ -t 1 ]]; then
    c_head=$'\033[2m'
    c_head_reset=$'\033[0m'
fi
printf '%s%*s   %-*s   %-*s   %-*s   %-*s   %-*s   %s%s\n' \
    "$c_head" \
    "$repo_width" "REP" \
    "$session_width" "SESSION" \
    "$state_width" "STATE" \
    "$agent_width" "AGENT" \
    "$age_width" "AGE" \
    "$pr_width" "PR" "BRANCH (WORKTREE)" \
    "$c_head_reset"

active_idx=()
open_idx=()
for i in "${!paths[@]}"; do
    if [[ "${state_cells[$i]}" == "open" ]]; then
        open_idx+=("$i")
    else
        active_idx+=("$i")
    fi
done

# Active rows render most-recently-used first (by last write). Clones with no
# session sort last among active; ties keep natural clone order via the index
# as a secondary key. Open rows are interchangeable, so they keep natural
# order untouched.
if (( ${#active_idx[@]} > 1 )); then
    sorted=()
    while IFS= read -r line; do sorted+=("${line#* }"); done < <(
        for i in "${active_idx[@]}"; do
            printf '%s %s\n' "${last_epoch_cells[$i]:-0}" "$i"
        done | sort -k1,1rn -k2,2n
    )
    active_idx=("${sorted[@]}")
fi

c_green='' c_yellow='' c_cyan='' c_orange='' c_red='' c_purple='' c_purple_dim='' c_link='' c_branch='' c_trunk='' c_reset=''
if [[ -t 1 ]]; then
    c_green=$'\033[32m'
    c_yellow=$'\033[33m'
    c_cyan=$'\033[36m'
    c_orange=$'\033[38;5;173m'  # muted terracotta
    c_purple=$'\033[38;5;135m'  # GitHub-merged purple (fixed palette index,
                                # so themes can't remap it into default text)
    c_purple_dim=$'\033[38;5;97m'  # muted step of the same hue, for the ⅄
                                   # glyph — annotation, not headline
    c_red=$'\033[31m'
    c_link=$'\033[4;34m'     # underlined blue: the classic "this is a link"
    c_branch=$'\033[38;5;139m'   # muted plum (256-color): a step brighter
                                 # than dim magenta, still recessive next to
                                 # STATE/SESSION. Fixed palette index, so
                                 # themes can't remap it into default text.
    c_trunk=$'\033[2m'       # dim: trunk is the baseline, let it recede
    c_reset=$'\033[0m'
fi

# PR cells become OSC 8 hyperlinks on a terminal with a GitHub origin —
# terminals without hyperlink support ignore the escapes and show the plain
# number. Non-tty output (tests, pipes) gets bare text.
web_url=$(origin_web_url)
use_links=0
[[ -t 1 && -n "$web_url" ]] && use_links=1

# Color the STATE word by meaning, not the whole row.
state_color() {
    case "$1" in
        open)               printf '%s' "$c_green"  ;;
        merged)             printf '%s' "$c_purple" ;;
        parked)             printf '%s' "$c_cyan"   ;;
        "in use"|pull|push) printf '%s' "$c_yellow" ;;
        broken)             printf '%s' "$c_red"    ;;
        *)                  printf '%s' ''          ;;
    esac
}

# Give each built-in agent a distinct visual identity. Unknown/custom agents
# keep the previous cyan styling so extending SPORK_AGENTS remains graceful.
agent_color() {
    case "$1" in
        Claude) printf '%s' "$c_orange" ;;
        Codex)  printf '%s' "$c_cyan"   ;;
        *)      printf '%s' "$c_cyan"   ;;
    esac
}

# Color AGE red once a repo hasn't been touched by a Claude session in a while.
STALE_THRESHOLD=$(( 7 * 86400 ))
age_color() {
    local last="$1"
    [[ -z "$last" ]] && { printf '%s' ''; return; }
    if (( now - last >= STALE_THRESHOLD )); then
        printf '%s' "$c_red"
    fi
}

# Print one row in REPO · SESSION · STATE · AGE · BRANCH order. Each column but
# the trailing BRANCH is padded to its width; color codes don't count toward
# width, so they wrap only the visible token. Every column pads by character
# count (pad_tail) rather than printf's byte width, so 1-column multibyte
# glyphs (the "—" placeholder in AGE/SESSION, or one in a session title) stay
# aligned. Cells already hold exactly what's shown — open clones carry a blank
# AGE/SESSION — so this just renders them.
print_row() {
    local i="$1"
    local name="${name_cells[$i]}"
    local session="${session_cells[$i]}"
    local state="${state_cells[$i]}"
    local agent="${agent_cells[$i]}"
    local age="${age_cells[$i]}"
    local pr="${pr_cells[$i]}"

    local sc; sc=$(state_color "$state")
    local agent_c; agent_c=$(agent_color "$agent")
    local ac=""; [[ -n "$age" ]] && ac=$(age_color "${last_epoch_cells[$i]}")
    # Trunk recedes (dim), anything else pops (bold magenta) — the branch
    # column's question is "is work parked here?", answered at a glance.
    local bc="$c_branch"
    [[ "${branch_cells[$i]}" == "$TRUNK_BRANCH" ]] && bc="$c_trunk"

    local name_tail state_tail agent_tail age_tail pr_tail sess_tail
    pad_tail name_tail  "$repo_width"    "$name"
    pad_tail state_tail "$state_width"   "$state"
    pad_tail agent_tail "$agent_width"   "$agent"
    pad_tail age_tail   "$age_width"     "$age"
    pad_tail pr_tail    "$pr_width"      "$pr"
    pad_tail sess_tail  "$session_width" "$session"

    # Clickable when the terminal supports OSC 8; underlined blue marks it
    # as a link. Padding counts only the visible "#123⅄", like the color
    # escapes above. The ⅄ merged glyph sits outside the hyperlink — the
    # number is the link, the glyph is annotation — and wears the muted
    # purple so the STATE word stays the louder of the two signals.
    local pr_out="" pr_num="${pr%⅄}"
    if [[ -n "$pr" ]]; then
        pr_out="${c_link}${pr_num}${c_reset}"
        if (( use_links )); then
            pr_out=$'\033]8;;'"$web_url/pull/${pr_num#\#}"$'\033\\'"$pr_out"$'\033]8;;\033\\'
        fi
        [[ "$pr" != "$pr_num" ]] && pr_out+="${c_purple_dim}⅄${c_reset}"
    fi

    printf '%s%s%s%s   %s%s   %s%s%s%s   %s%s%s%s   %s%s%s%s   %s%s   %s\n' \
        "$name_tail" "$sc" "$name" "$c_reset" \
        "$session" "$sess_tail" \
        "$sc" "$state" "$c_reset" "$state_tail" \
        "$agent_c" "$agent" "$c_reset" "$agent_tail" \
        "$ac" "$age" "$c_reset" "$age_tail" \
        "$pr_out" "$pr_tail" \
        "${bc}${branch_label_cells[$i]}${c_reset}"
}

# Active clones first, then open ones (the grabbable answer) last.
for i in ${active_idx[@]+"${active_idx[@]}"}; do print_row "$i"; done
for i in ${open_idx[@]+"${open_idx[@]}"}; do print_row "$i"; done

# Reclaimable clones, for the footer's nudge (verdict rows only — occupied
# or drifted ones already lost the merged state upstream). Worktrees are not
# `just clean` targets, so a merged worktree row stays out of the nudge.
merged_names=()
for i in "${!paths[@]}"; do
    [[ -n "${worktree_cells[$i]}" ]] && continue
    [[ "${state_cells[$i]}" == "merged" ]] && merged_names+=("${name_cells[$i]}")
done

# Join "$@" with " · ".
join_dot() {
    local out="" sep=" · "
    local p
    for p in "$@"; do
        if [[ -z "$out" ]]; then out="$p"; else out="${out}${sep}${p}"; fi
    done
    printf '%s' "$out"
}

# Count comma-separated items (empty string -> 0).
csv_count() {
    [[ -z "$1" ]] && { echo 0; return; }
    local IFS=','
    # shellcheck disable=SC2206
    local arr=($1)
    echo "${#arr[@]}"
}

# Format CSV "a,b,c" as "a, b, c".
csv_human() {
    printf '%s' "${1//,/, }"
}

print_footer() {
    local dim='' reset=''
    if [[ -t 1 ]]; then
        dim=$'\033[2m'
        reset=$'\033[0m'
    fi

    # The reclaim nudge: merged rows are latent capacity, so the remedy is
    # printed next to the signal — bare enough to run on reflex. Joins the
    # last-sync line when one renders, stands alone otherwise.
    local note="" joined="" n
    for n in ${merged_names[@]+"${merged_names[@]}"}; do
        joined+="${joined:+, }$n"
    done
    if (( ${#merged_names[@]} == 1 )); then
        note="1 merged — \`just clean $joined\` reclaims it"
    elif (( ${#merged_names[@]} > 1 )); then
        note="${#merged_names[@]} merged ($joined) — \`just clean <name>\` reclaims them"
    fi

    if [[ -d "$LOCK_DIR" ]]; then
        local started elapsed rel
        started=$(stat -f %B "$LOCK_DIR" 2>/dev/null || echo 0)
        if (( started > 0 )); then
            elapsed=$(( $(date +%s) - started ))
            rel=$(format_relative "$elapsed")
            printf '\n%ssyncing in background (started %s ago)%s\n' "$dim" "$rel" "$reset"
        else
            printf '\n%ssyncing in background%s\n' "$dim" "$reset"
        fi
        [[ -n "$note" ]] && printf '%s%s%s\n' "$dim" "$note" "$reset"
        return 0
    fi

    local last="$RUNTIME_DIR/last-sync"
    if [[ ! -f "$last" ]]; then
        [[ -n "$note" ]] && printf '\n%s%s%s\n' "$dim" "$note" "$reset"
        return 0
    fi

    local line; line=$(cat "$last")
    local epoch duration pulled fetched failed
    epoch="${line%% *}"; line="${line#* }"
    duration="${line%% *}"; line="${line#* }"
    # Remaining tokens are pulled=... fetched=... failed=...
    pulled="${line#*pulled=}"; pulled="${pulled%% *}"
    fetched="${line#*fetched=}"; fetched="${fetched%% *}"
    failed="${line#*failed=}"; failed="${failed%% *}"

    local elapsed; elapsed=$(( $(date +%s) - epoch ))
    local rel; rel=$(format_relative "$elapsed")

    local parts=()
    [[ -n "$pulled" ]]  && parts+=("pulled $(csv_human "$pulled")")
    [[ -n "$fetched" ]] && parts+=("fetched $(csv_count "$fetched")")
    if [[ -n "$failed" ]]; then
        local nf; nf=$(csv_count "$failed")
        parts+=("$nf failed ($(csv_human "$failed"))")
    fi
    [[ -n "$note" ]] && parts+=("$note")

    if (( ${#parts[@]} == 0 )); then
        printf '\n%slast sync %s ago (%ss)%s\n' "$dim" "$rel" "$duration" "$reset"
    else
        printf '\n%slast sync %s ago (%ss): %s%s\n' "$dim" "$rel" "$duration" "$(join_dot "${parts[@]}")" "$reset"
    fi
}

print_footer
