#!/bin/bash
# status-all.sh — one-line status per clone in this spork workspace.
#
# Read-only: uses local ref state. Run `just fetch` (or `just sync`) first
# if you want fresh ahead/behind counts against origin.

set -uo pipefail
export SPORK_READ_ONLY=1 GIT_NO_LAZY_FETCH=1 GIT_OPTIONAL_LOCKS=0 GIT_NO_REPLACE_OBJECTS=1
if (( $# > 1 )) || [[ -n "${1:-}" && "$1" != --all ]]; then
    echo "usage: just status [--all]" >&2
    exit 2
fi
show_all=${1:-}
# shellcheck source=_lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/_lib.sh"

# format_relative lives in _lib.sh (shared with log-all.sh).

# Longest SESSION title rendered before truncation with an ellipsis. The column
# is last, so this only bounds row length — it never affects other columns.
SESSION_MAX=56

# Newer workspace libraries separate pool clones from all checkouts.
paths=()
while IFS= read -r line; do
    [[ -L "${line%/}" ]] || paths+=("$line")
done < <(if declare -F spork_checkouts >/dev/null; then spork_checkouts; else spork_clones; fi)

if (( ${#paths[@]} == 0 )); then
    echo "0 open · 0 in use · 0 parked · 0 reclaimable"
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

reason_width=6
export ORIGIN_URL TRUNK_BRANCH

tmp=$(mktemp -d "${TMPDIR:-/tmp}/spork-status.XXXXXX")
trap 'rm -rf "$tmp"' EXIT

# Session discovery is command-scoped: in particular, Codex's global session
# tree is walked once here rather than once in every per-clone worker.
spork_session_inventory_build "$tmp/sessions" "${paths[@]}"
export SPORK_SESSION_INVENTORY_FILE="$tmp/sessions"

# The process sweep (ps+lsof) runs as one more background job alongside
# the per-clone workers — occupancy isn't needed until render time, so its
# latency hides under theirs. spork_procs just prints the cached sweep when
# a caller (or test) pre-loaded one.
(
    if [[ "${SPORK_PROC_SWEEP_LOADED:-0}" == 1 ]]; then
        spork_procs
    else
        lifecycle processes || touch "$tmp/unknown"
    fi
) >"$tmp/procs" &

for i in "${!paths[@]}"; do
    spork_newest_session "${paths[$i]}" >"$tmp/$i" &
done
wait

# Adopt the sweep for the occupancy checks below (read by the sourced
# spork_procs; shellcheck can't see through the indirection).
# shellcheck disable=SC2034
SPORK_PROC_SWEEP=$(cat "$tmp/procs")
# shellcheck disable=SC2034
SPORK_PROC_SWEEP_LOADED=1

# Overlay occupancy after the process sweep. Run the lifecycle probes in
# parallel with any occupant-specific session lookups.
#
# SESSION/AGE on an occupied row must describe the occupant's own session, not
# merely the clone's newest transcript: a freshly launched agent may not have
# written one yet (agents persist transcripts on the first message), so the
# newest transcript can be a finished session — of a different agent or a
# previous run of the same one. The claim's epoch settles it: the claim is
# taken right before the agent launches, so only post-claim activity is the
# occupant's (spork_occupant_session). Process-only occupancy has no claim
# time, so it degrades to scoping by the observed agent alone.
declare -a agent_probes=() epoch_probes=() session_probes=() live_agent_probes=()
for i in "${!paths[@]}"; do
    session_info=$(<"$tmp/$i")
    agent="${session_info%%|*}"
    session_rest="${session_info#*|}"
    last_epoch="${session_rest%%|*}"
    session="${session_rest#*|}"
    occupied=0
    [[ -e "$tmp/unknown" ]] && occupied='?'
    live_agent="" claim_ts=""
    if clone_occupied "${paths[$i]}"; then
        occupied=1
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
    python3 -B "$SPORK_DIR/tools/status.py" "$BASE_DIR" "$(basename "${paths[$i]}")" \
        "${last_epoch:-0}" "$occupied" >"$tmp/$i.status" 2>/dev/null &
    agent_probes+=("$agent")
    epoch_probes+=("$last_epoch")
    session_probes+=("$session")
    live_agent_probes+=("$live_agent")
    if [[ "$occupied" == 1 ]]; then
        if [[ -n "$claim_ts" || ( -n "$live_agent" && "$live_agent" != "$agent" ) ]]; then
            spork_occupant_session "${paths[$i]}" "$live_agent" "$claim_ts" \
                >"$tmp/$i.late-session" &
        fi
    fi
done
wait

active_idx=() open_idx=() linked_idx=() reason_cells=()
in_use=0 parked=0 reclaimable=0 working=0
agent_width=5    # min for "AGENT" header
declare -a name_cells=() branch_cells=() state_cells=() agent_cells=() age_cells=() last_epoch_cells=() session_cells=() pr_cells=()
for i in "${!paths[@]}"; do
    name=$(basename "${paths[$i]}")
    {
        IFS= read -r branch
        IFS= read -r state
        IFS= read -r reason
        IFS= read -r parent
    } < "$tmp/$i.status"
    if [[ -z "$state" ]]; then
        state=unknown
        reason="probe unavailable"
    fi
    ref="$branch"
    if [[ -f "${paths[$i]}.git" ]]; then
        linked_idx+=("$i")
        branch+=" ($name)"
        name=${parent:-?}
    else
        case "$state" in
            open) open_idx+=("$i");;
            "in use") ((in_use++));;
            merged|reclaimable) ((reclaimable++));;
            syncing|cleaning|reclaiming|restoring|archiving|busy) ((working++));;
            *) ((parked++));;
        esac
        [[ "$state" == open ]] || active_idx+=("$i")
    fi
    reason_cells+=("$reason")
    (( ${#reason} > reason_width )) && reason_width=${#reason}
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
    pr_info=$(pr_info_for_branch "$ref")
    if [[ -n "$pr_info" ]]; then
        pr="#${pr_info%%|*}"
        pr_rest="${pr_info#*|}"
        [[ "${pr_rest%%|*}" == "merged" ]] && pr+="⅄"
    fi

    name_cells+=("$name")
    branch_cells+=("$branch")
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
printf '%s open · %s in use · %s parked · %s reclaimable' "${#open_idx[@]}" "$in_use" "$parked" "$reclaimable"
(( working )) && printf ' · %s under maintenance' "$working"
printf '\n'
if (( reclaimable )); then
    printf 'Local estimate · verify with just reclaim --dry-run\n'
fi
header() {
    printf '%s%*s   %-*s   %-*s   %-*s   %-*s   %-*s   %-*s   %s%s\n' \
        "$c_head" "$repo_width" REP "$session_width" SESSION "$state_width" STATE \
        "$reason_width" REASON "$agent_width" AGENT "$age_width" AGE "$pr_width" PR "$1" "$c_head_reset"
}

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
        merged|reclaimable) printf '%s' "$c_purple" ;;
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

    printf '%s%s%s%s   %s%s   %s%s%s%s   %-*s   %s%s%s%s   %s%s%s%s   %s%s   %s\n' \
        "$name_tail" "$sc" "$name" "$c_reset" \
        "$session" "$sess_tail" \
        "$sc" "$state" "$c_reset" "$state_tail" \
        "$reason_width" "${reason_cells[$i]}" \
        "$agent_c" "$agent" "$c_reset" "$agent_tail" \
        "$ac" "$age" "$c_reset" "$age_tail" \
        "$pr_out" "$pr_tail" \
        "${bc}${branch_cells[$i]}${c_reset}"
}

if (( ${#active_idx[@]} )) || [[ -n "$show_all" && ${#open_idx[@]} -gt 0 ]]; then
    header BRANCH
    for i in ${active_idx[@]+"${active_idx[@]}"}; do print_row "$i"; done
    if [[ -n "$show_all" ]]; then
        for i in ${open_idx[@]+"${open_idx[@]}"}; do print_row "$i"; done
    fi
fi
if (( ${#linked_idx[@]} )); then
    printf '\nLinked worktrees (outside pool)\n'
    header 'BRANCH (WORKTREE)'
    for i in "${linked_idx[@]}"; do print_row "$i"; done
fi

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
    local arr
    IFS=, read -r -a arr <<<"$1"
    echo "${#arr[@]}"
}

# Format CSV "a,b,c" as "a, b, c".
csv_human() {
    printf '%s' "${1//,/, }"
}

# sync-bg saves the first line without "reclaim: ". Older passes omit archived.
# last-sync accepts whitespace separators, last-reclaim uses literal spaces.
# BASH_REMATCH holds reclaimed (1), refreshed (2) and optional archived (4).
match_maintenance() {
    local sep=$2
    local pattern="^reclaimed=([0-9]+)${sep}refreshed=([0-9]+)${sep}skipped=[0-9]+(${sep}archived=([0-9]+))?$"
    [[ "$1" =~ $pattern ]]
}

print_footer() {
    local dim='' reset=''
    if [[ -t 1 ]]; then
        dim=$'\033[2m'
        reset=$'\033[0m'
    fi

    if lifecycle syncing; then
        local started
        started=$(stat -f %m "$RUNTIME_DIR/sync.flock" 2>/dev/null)
        if [[ "$started" =~ ^[0-9]+$ ]]; then
            printf '\n%ssyncing in background (started %s ago)%s\n' "$dim" "$(format_relative "$((now - started))")" "$reset"
        else
            printf '\n%ssyncing in background%s\n' "$dim" "$reset"
        fi
    fi

    local last="$RUNTIME_DIR/last-sync"
    [[ -f "$last" ]] || return 0
    local epoch duration pulled fetched failed maintenance
    read -r epoch duration pulled fetched failed maintenance < "$last"
    [[ "$epoch" =~ ^[0-9]{1,11}$ && "$duration" =~ ^[0-9]+$ &&
        "$pulled" == pulled=* && "$fetched" == fetched=* && "$failed" == failed=* ]] || return 0
    epoch=$((10#$epoch))
    pulled=${pulled#pulled=}
    fetched=${fetched#fetched=}
    failed=${failed#failed=}

    local elapsed; elapsed=$(( $(date +%s) - epoch ))
    local rel; rel=$(format_relative "$elapsed")

    local parts=()
    if match_maintenance "$maintenance" '[[:space:]]'; then
        parts+=("${BASH_REMATCH[2]} updated" "${BASH_REMATCH[1]} reclaimed")
        if [[ -n "${BASH_REMATCH[4]:-}" ]]; then parts+=("${BASH_REMATCH[4]} archived"); fi
    fi
    [[ -n "$pulled" ]]  && parts+=("pulled $(csv_human "$pulled")")
    [[ -n "$fetched" ]] && parts+=("fetched $(csv_count "$fetched")")
    if [[ -n "$failed" ]]; then
        local nf; nf=$(csv_count "$failed")
        parts+=("$nf failed ($(csv_human "$failed"))")
    fi

    if (( ${#parts[@]} == 0 )); then
        printf '\n%slast sync %s ago (%ss)%s\n' "$dim" "$rel" "$duration" "$reset"
    else
        printf '\n%slast sync %s ago (%ss): %s%s\n' "$dim" "$rel" "$duration" "$(join_dot "${parts[@]}")" "$reset"
    fi
}

# A newer manual pass can replace this report. Read header and details together.
print_last_reclaim() {
    local header
    IFS= read -r header || [[ -n "$header" ]] || return 0
    [[ "$header" == "reclaim: "* ]] || return 0
    match_maintenance "${header#reclaim: }" ' ' || return 0
    printf 'Last %s\n' "$header"
    awk '/: (reclaimed|refreshed) / || /just restore /'
}

print_footer
if [[ -s "$RUNTIME_DIR/last-reclaim" ]]; then
    print_last_reclaim < "$RUNTIME_DIR/last-reclaim"
fi
