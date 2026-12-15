"""One bounded pass over the pool. PR decoration caches never authorize reuse."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from lifecycle import Clone, Refused, lock, require


DAY = 86400


def ancestor(clone, older, newer):
    result = subprocess.run(["git", "-C", clone.path, "merge-base", "--is-ancestor", older, newer])
    require(result.returncode in (0, 1), "unknown ancestry")
    return result.returncode == 0


def current_pr(slug, branch):
    number = re.fullmatch(r"pr-([0-9]+)", branch)
    fields = "number,state,headRefOid,headRefName,isCrossRepository,closedAt"
    if number:
        query = ["view", number[1]]
    else:
        query = ["list", "--head", branch, "--state", "all", "--limit", "100"]
    try:
        raw = subprocess.check_output(["gh", "pr", *query, "--repo", slug, "--json", fields],
                                      stderr=subprocess.PIPE, timeout=20)
        rows = json.loads(raw)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise Refused("PR verification unavailable")
    if number:
        require(rows["number"] == int(number[1]), "wrong PR number")
        return rows
    require(isinstance(rows, list) and len(rows) < 100, "incomplete PR history")
    if not rows:
        return None
    for row in rows:
        require(row["headRefName"] == branch and row["isCrossRepository"] is False
                and type(row["number"]) is int, "ambiguous PR branch")
    # Never select a historical merge over a newer use of the same name.
    return max(rows, key=lambda row: (row["state"] == "OPEN", row["number"]))


def has_object(clone, oid):
    return subprocess.run(["git", "-C", clone.path, "cat-file", "-e", oid],
                          stderr=subprocess.PIPE).returncode == 0


def reason_for(clone, slug, idle, dry, session):
    if clone.branch == clone.trunk:
        return "clean trunk"
    pr = current_pr(slug, clone.branch) if slug else None
    reason = "inactive branch"
    if pr:
        state, oid = pr["state"], pr["headRefOid"]
        require(state in ("MERGED", "CLOSED", "OPEN") and re.fullmatch("[0-9a-f]{40}", oid),
                "invalid PR data")
        # A squash merge may leave no reachable copy of the PR tip on trunk.
        # Fetch only the PR ref, without updating any local branch or FETCH_HEAD.
        if state != "OPEN" and clone.head != oid and not has_object(clone, oid):
            require(not dry, "fetch required to verify PR ancestry")
            before = clone.fingerprint
            inspect_idle(clone, clone.key, session, dry)
            require(before == clone.fingerprint, "changed before PR fetch")
            clone.git("fetch", "--quiet", "--no-tags", "--no-prune", "--no-write-fetch-head",
                      "--refmap=", "origin", f"refs/pull/{pr['number']}/head")
            require(has_object(clone, oid), "PR head unavailable")
        if state == "OPEN":
            reason = "open PR"
        elif clone.head == oid or ancestor(clone, clone.head, oid):
            if state == "MERGED":
                return f"merged PR #{pr['number']}"
            closed = datetime.fromisoformat(pr["closedAt"].replace("Z", "+00:00"))
            require(closed.tzinfo and closed.timestamp() <= time.time(), "invalid PR close time")
            require(time.time() - closed.timestamp() >= DAY, "closed less than 24h")
            require(clone.has_baseline and idle >= DAY, "closed PR, idle less than 24h")
            return f"closed PR #{pr['number']}, idle 24h"
        else:
            reason = "reused branch"
    require(clone.has_baseline, f"{reason}, unknown idle age")
    require(idle >= 7 * DAY, f"{reason}, idle less than 7d")
    return f"{reason}, idle 7d"


def inspect_idle(clone, key, session, dry):
    idle = clone.check("reclaim", key, dry=dry, session=session)
    require(not clone.dirty, "dirty, snapshot required")
    require(clone.branch != "(detached)", "detached HEAD")
    require(clone.standalone(), "linked-worktrees")
    return idle


def maintain(clone, key, session, occupied, slug, dry, fresh):
    idle = inspect_idle(clone, key, session, dry)
    require(not occupied, "in use (process)")
    sync = fresh is not None
    if sync:
        require(clone.path.name in fresh, "mirror fetch unavailable")
    before = clone.fingerprint
    reason = reason_for(clone, slug, idle, dry, session)
    trunk = clone.trunk
    local = clone.git("rev-parse", "--verify", f"refs/heads/{trunk}^{{commit}}").decode().strip()
    tracking = f"refs/remotes/origin/{trunk}"
    remote = str(clone.runtime / "mirror.git") if sync else "origin"
    ref = f"refs/heads/{trunk}"
    if dry or sync:
        row = clone.git("ls-remote", "--exit-code", remote, ref).decode().strip()
        target, name = row.split("\t")
        require(name == ref, "wrong remote ref")
    else:
        inspect_idle(clone, key, session, dry)
        require(before == clone.fingerprint, "changed before fetch")
        clone.git("fetch", "--quiet", "--no-tags", "--no-prune", "--refmap=", "origin",
                  f"{ref}:{tracking}")
        target = clone.git("rev-parse", "--verify", tracking).decode().strip()

    if local != target:
        if dry and not has_object(clone, target):
            raise Refused(f"{reason}, fetch required to verify fast-forward")
        require(ancestor(clone, local, target), "unpushed or diverged trunk")
    if clone.branch == trunk and local == target:
        return "skipped", "trunk up to date"
    action = "refreshed" if clone.branch == trunk else "reclaimed"
    if dry:
        return action, reason

    def recheck(expected):
        current_idle = inspect_idle(clone, key, session, False)
        require(clone.fingerprint == expected and current_idle >= idle, "workspace activity changed")
        require(clone.git("rev-parse", "--verify", tracking).decode().strip() == target,
                "origin tracking ref not refreshed")
        require(clone.git("rev-parse", "--verify", ref).decode().strip() == local, "trunk changed")

    recheck(before)
    if clone.branch != trunk:
        clone.git("switch", "--quiet", "--no-guess", "--no-overwrite-ignore", trunk)
        clone.inspect()
        require(clone.key == key and clone.branch == trunk and clone.head == local
                and not clone.dirty, "changed during switch")
        clone.observe(sync=True)
        recheck(clone.fingerprint)
    if local != target:
        clone.git("merge", "--quiet", "--ff-only", "--no-overwrite-ignore", target)
    clone.inspect()
    require(clone.key == key and clone.branch == trunk and clone.head == target
            and not clone.dirty, "changed during refresh")
    clone.observe(sync=True)
    return action, reason


def main(root, slug, mode, flag=""):
    root = Path(root).resolve()
    dry = flag == "--dry-run"
    fresh = set(Path(flag).read_text().splitlines()) if mode == "sync" else None

    def worker(line):
        name, session, occupied = line.rstrip("\n").split("\t")
        try:
            clone = Clone(root, name)
            key = clone.checkout_id()
            if dry:
                stream = clone.mutex.open() if clone.mutex.exists() else nullcontext()
            else:
                clone.mutex.parent.mkdir(parents=True, exist_ok=True)
                stream = clone.mutex.open("a")
            with stream as handle:
                if handle:
                    lock(handle.fileno(), "" if dry else "reclaiming")
                result, reason = maintain(clone, key, int(session), occupied == "1",
                                          slug, dry, fresh)
        except subprocess.CalledProcessError as error:
            operation = error.cmd[0]
            if operation == "git":
                operation += " " + error.cmd[error.cmd.index("-C") + 2]
            result, reason = "skipped", f"{operation} failed"
        except (Refused, OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError) as error:
            result, reason = "skipped", str(error)
        return name, result, reason

    lines = []
    counts = dict(reclaimed=0, refreshed=0, skipped=0)
    preview = {"reclaimed": "would reclaim", "refreshed": "would refresh", "skipped": "skip"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for name, result, reason in pool.map(worker, sys.stdin):
            counts[result] += 1
            lines.append(f"{name}: {preview[result] if dry else result} ({reason})")
    summary = " ".join(f"{key}={value}" for key, value in counts.items())
    report = "\n".join([f"{'dry-run' if dry else 'reclaim'}: {summary}", *lines]) + "\n"
    print(report, end="")
    if not dry:
        runtime = root / ".spork.local/runtime"
        with tempfile.NamedTemporaryFile(dir=runtime, mode="w", delete=False) as out:
            out.write(report)
        os.replace(out.name, runtime / "last-reclaim")


if __name__ == "__main__":
    main(*sys.argv[1:])
