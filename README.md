# spork

spork is a pool manager for coding-agent workspaces. It keeps clones
of your repo (`p1`, `p2`, `p3`, …) and drops you into the next free
one. Use any prefix you like (`p`, `clone-`, etc).

- `just claude` / `just codex` — grabs a free clone and starts a
  session in it
- `just status` — shows pool capacity and which session lives where
- `just sync` — updates every clone in the background
- `just resume` — picks a past session back up

The clones share one local git mirror. Cheap to create, one download
updates them all.

### Start a new session

```console
$ just sync                  # prints status, syncs in background
2 open · 1 in use · 1 parked · 0 reclaimable
REP   SESSION                       STATE    REASON                     AGENT    AGE   PR    BRANCH
 p1   Fix image cache expiry bug    in use                              Claude   2m    #12   fix/cache
 p2   Spike: sqlite cache backend   parked   dirty, idle less than 7d   Codex    5d          spike

$ just claude [my prompt]    # starts claude in p3

# just codex                 # or codex
```

### Return to a previous session

```console
$ just log
AGE  AGENT   REP  ID        SESSION
2m   Claude  p1   feb693a8  Fix image cache expiry bug    (in use)
5d   Codex   p2   4082b292  Spike: sqlite cache backend

$ just resume p2             # reopens p2's last session
```

### Or use the [shell shortcuts](#shell-shortcuts)

```console
$ js                         # just sync - prints status, updates in background
2 open · 1 in use · 1 parked · 0 reclaimable
REP   SESSION                       STATE    REASON                     AGENT    AGE   PR    BRANCH
 p1   Fix image cache expiry bug    in use                              Claude   2m    #12   fix/cache
 p2   Spike: sqlite cache backend   parked   dirty, idle less than 7d   Codex    5d          spike

$ jc [my prompt]             # just claude - starts claude in next open clone

# jx [my prompt]             # or codex
```

### Archive and restore work

From the workspace root, close the session and any shells in the clone first.

```console
$ just archive p5 "waiting for feedback"    # prints the full archive ID
$ just archived                             # newest first
$ just restore p5                           # newest snapshot of p5
$ just restore <full-archive-id>            # one specific snapshot
```

Archiving leaves the clone in place. The optional reason defaults to
`manual`. The listing shows ID, UTC time, clone, branch, commit, reason,
agent, session ID and title. Session fields use the newest discoverable
session and can be empty. Restoring recovers files, not the transcript.

Each snapshot includes the history reachable from HEAD, even unpushed
commits, the staged tree and the working files including non-ignored
untracked files. Git modes, symlinks and binary data survive. Ignored
untracked files, empty directories, other branches, stashes, filesystem
metadata and external object stores such as LFS are outside the snapshot.
Use full SHA-1 clones on named branches. Spork refuses linked worktrees
and their parents, shallow history, submodules, conflicted or special
index entries, and content it cannot reproduce byte for byte.

Archives live indefinitely in the private, unencrypted workspace directory
`.spork.local/archives/`. Treat it as sensitive and budget for a full Git
pack per snapshot. Spork validates the pack and recreates both trees in
an empty repository before publishing by atomic rename. Interrupted writes
stay out of the listing. Restore verifies again without the source or mirror.
If a manifest is damaged, use an intact archive's full ID.

Restore locks and claims a ready clone with the same origin. It skips
occupied, pinned and incompatible targets, including ignored path collisions.
It creates the original branch if available, otherwise a new
`spork-restore-<ID prefix>` branch. It prints the destination and releases
the claim when done. Both success and failure leave the archive available.
If Git fails during checkout, inspect the target for a partially applied
tree or new branch before retrying.

For maintenance workers, source `tools/_lib.sh` and `tools/archive.sh`.
Under one `begin_clone "$name" archiving` lock, capture
`id=$(archive_locked "$name" "$reason")` and require
`archive_matches_locked "$name" "$id"` before any cleanup. Both must
succeed. The latter revalidates the pack, clone identity, branch, HEAD,
index and working files. Repeat idle and session policy checks under that
same lock. These helpers never clean the source or authorize a later reset.

## Setup

### New workspace

```console
$ git clone git@github.com:bentzou/spork.git ~/Code/spork    # once, anywhere

$ mkdir -p ~/Code/myrepo && cd ~/Code/myrepo    # will hold all the clones
$ ln -s ~/Code/spork .spork                     # wires spork into the workspace

$ ./.spork/init git@github.com:me/myrepo.git
Initialized spork workspace
  Cloning mirror from origin (one-time, full history) ..... done
  Cloned p1 → main @ 9da80fe

Workspace ready. Try `just status`, then `just claude` to grab p1.

$ just clone 2                                  # grow the pool
Cloned p2 → main @ 9da80fe
Cloned p3 → main @ 9da80fe
```

`init` is safe to re-run, and everything spork creates lives inside the
workspace directory — delete the directory to undo setup entirely.

### Shell shortcuts

Add these to your shell config to jump into a free clone from
anywhere:

```bash
js () { cd ~/Code/myrepo && just sync; }
jc () {
   local p
   p=$(cd ~/Code/myrepo && ./.spork/tools/claim.sh "$$") || return
   cd "$p"
   claude "$@"
   ( cd ~/Code/myrepo && ./.spork/tools/release.sh "$p" "$$" )
}
jx () {
   local p
   p=$(cd ~/Code/myrepo && ./.spork/tools/claim.sh "$$" codex) || return
   cd "$p"
   codex "$@"
   ( cd ~/Code/myrepo && ./.spork/tools/release.sh "$p" "$$" )
}
```

## How it works

`just sync-setup` creates one shared mirror of your repo, and every
clone borrows its git history from it. History lives on disk once, no
matter how many clones you have. `just clone` needs no network and
almost no disk. `just sync` downloads new commits once and hands them
to each eligible clone.

### Why full clones instead of worktrees?

Spork uses full clones because the isolation is
simpler and more complete: worktrees share branches, config, and
hooks, so several agents working at once collide, while a clone is a
full, ordinary repo — whatever an agent does in one can't affect the
others, and deleting the directory removes it entirely. And the
shared mirror means this costs no more disk than worktrees would.
A worktree backend may still be added later.

### Reading pool status

`just status` counts each full clone once. Open clones are ready to claim.
Use `just status --all` to show their names in natural order after the active
rows. In-use rows describe the current occupant. Parked includes pinned,
recently edited, ahead or behind, and uncertain checkouts. STATE and REASON explain
each row. A clone being updated shows `syncing` and counts separately under
maintenance. Linked worktrees beside a clone appear in their own section
with the parent in REP and the folder after the branch. They add no slots.

Reclaimable is a local estimate, including eligible merged branches
and dirty clones due for archiving. Status
applies the same checkout, inactivity, PR ancestry and fast-forward rules as
`just reclaim --dry-run` using cached PRs and local origin refs. Missing
activity cannot satisfy an idle threshold. Missing remote refs or a stale
cache can change the estimate. Run the dry run for fresh remote checks.
AGE describes the displayed session. A dash means no session is known.

Status does no network calls and writes no activity, locks, refs or index.
The footer shows the last sync's updates, reclamations and fetch results
when available. The latest reclaim pass can be newer, so its totals and
changed clones appear separately.

### Clone safety and activity

Pool commands need Python 3, Git, `ps` and `lsof`. Run them from the workspace
root. A terminal, agent or server with its working directory in a clone or a
subdirectory keeps it occupied. Named sessions can resume on a dirty tree or
a feature branch, but even a parked shell blocks a new claim. Dedicated SQL
tunnel groups can be closed only after checking for other occupants.

Claim, release, clean, fetch, pull and sync coordinate through a kernel lock
per clone. A worker skips or refuses a busy clone. Status shows `syncing`
or `cleaning` while the worker holds its lock. Lock files under
`.spork.local/runtime/locks/` and `sync.flock` stay on disk. Leave them in
place. The OS releases a lock when its last holder exits, even after a crash.
Claims are published as complete directories and checked by PID and process
start time. A dead owner's claim can be replaced. A malformed claim needs
inspection before the clone can be reused.

Use `just pin p1` to reserve a clone and `just unpin p1` to release the
pin. Pins persist in `.spork.local/runtime/pins/` and block claims, sync
and cleaning, including `--force`. An owner can still release a claim.
Only full clones with their own `.git` directory and the configured origin
are mutation targets. Missing process information, inconsistent Git state
and uncertain identity stop maintenance. The locks coordinate Spork workers.
An external program can still change files after the last check.

Workers record observations in `.spork.local/runtime/activity/<name>`.
The first observation of a clone or replacement starts a fresh baseline.
Session activity includes claims, releases and observed transcript times.
Workspace activity includes occupancy, branch and HEAD changes and edits
to tracked or untracked files visible to Git. Ignored files and changes made
and undone between observations are invisible. A successful sync records
the resulting Git state without advancing activity. Status keeps AGE tied
to the displayed session. Policy measures idle time from the latest of the
baseline, session and workspace timestamps.

### Automatic reclaim

`just reclaim --dry-run` previews each decision. It can query GitHub and
read remote refs, but never fetches objects, creates runtime files or
changes activity, claims, refs, the index or the working tree. If a commit
is missing locally, the preview explains which check needs a fetch.

`just reclaim` runs one pass. Background sync runs the same policy after
refreshing the mirror. When no free clone is available, a pool claim runs
one pass and retries once. No service runs between commands. `just status`
shows the last pass's counts and changed clones. Background runs also record them
in `.spork.local/runtime/sync.log`.

| Clean and unoccupied checkout | When it returns to current trunk |
| --- | --- |
| Trunk | Immediately, by fast-forward only. |
| Merged PR | Immediately if the local tip equals or is an ancestor of the PR head, including squash merges. |
| Closed, unmerged PR covering this tip | After both 24 hours closed and 24 hours idle. |
| Other branches, including open PRs and branches with new local commits | After seven days idle. |

For clean branches on GitHub, reclaim queries `gh` directly. The cached PR column is
only a hint. An open PR or newer use of a branch supersedes an old merge.
`pr-123` resolves by number. Failed or ambiguous lookups skip the clone.
Non-GitHub branches use the seven-day rule.

**Dirty clones require seven full days of observed inactivity**, including
dirty trunk and branches whose PR has merged or closed. PR state cannot
shorten that wait. Pin work you want to keep in place. A preview checks
the file inventory and reports the planned archive. Only a real run can
verify available space and rehearse recovery.

Under the clone lock, Spork writes the same permanent snapshot as
`just archive`, verifies recovery in an empty repository and checks the
published copy again. It compares the staged tree and actual working
file bytes and modes with the archive, then rechecks session activity,
occupancy, identity, pins and refs. Unsupported files, failed detection,
concurrent changes and archive errors stop cleanup. Spork uses a temporary
index to return only saved paths to HEAD, leaving ignored files alone.
It then switches to trunk and fast-forwards as for a clean clone.

The report includes the reason, full ID and `just restore <ID>` command.
`archived` counts snapshots separately from successful reclamations. If
cleanup or a later Git step fails, inspect the clone for partial changes
and use the ID to recover into another open clone. Archives never expire.

Reclaim leaves local branches and their unpushed commits intact. It skips
ahead or diverged trunk, linked worktrees and their parents, detached HEAD,
live claims, parked terminals, servers, pins and uncertain states. It
never runs `git clean` or forces checkout.

## Config

`init` fills in `.spork.local/config` for you. Usually the only
setting to add yourself is `POST_CLONE`.

| Setting | What it does |
| --- | --- |
| `TRUNK_BRANCH` | The branch the pool revolves around — `init` detects it, so set it only when your team works off something else (e.g. `dev`). |
| `CLONE_PREFIX` | Clone naming: `p` gives `p1`, `p2`, `p3`, …. |
| `POST_CLONE` | Command run inside each new clone to make it runnable, e.g. `'bun install && bun run db:setup'`. |

## Commands

### use — day-to-day work

| Command | What it does |
| --- | --- |
| `just claude "hello world"` | Start a session in a free clone, with an optional prompt. |
| `just codex "hello world"` | Start a session in a free clone, with an optional prompt. |
| `just status [--all]` | Show pool capacity and activity. Include open rows with `--all`. |
| `just sync` | Update everything in the background. |

### manage — take care of the pool

| Command | What it does |
| --- | --- |
| `just clean <name>` | Reset a clone back to `open`. |
| `just clone [N]` | Add N clones to the pool (default 1). |
| `just pull` | Update every clean clone. |
| `just pin <name>` / `just unpin <name>` | Protect a clone or remove its pin. |
| `just reclaim [--dry-run]` | Return eligible clones to trunk or preview decisions. |

### advanced — session history

| Command | What it does |
| --- | --- |
| `just archive <name> [reason]` | Save work without cleaning the clone. |
| `just archived` | List saved snapshots. |
| `just restore <name\|ID>` | Recover a snapshot in a ready clone. |
| `just log [N]` | List recent sessions. |
| `just next` | Print the path of the next open clone. |
| `just resume <id\|name>` | Reopen a past session. |
