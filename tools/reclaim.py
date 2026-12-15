"""One bounded pass over the pool. PR decoration caches never authorize reuse."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

import archive
from lifecycle import Clone, Refused, lock, require
from pr_lookup import current_pr


DAY = 86400


def ancestor(clone, older, newer):
    result = subprocess.run(["git", "-C", clone.path, "merge-base", "--is-ancestor", older, newer])
    require(result.returncode in (0, 1), "unknown ancestry")
    return result.returncode == 0


def has_object(clone, oid):
    return subprocess.run(["git", "-C", clone.path, "cat-file", "-e", oid],
                          stderr=subprocess.PIPE).returncode == 0


def reason_for(clone, pr, idle, dry=True, session=0):
    if clone.dirty:
        require(clone.has_baseline, "dirty, unknown idle age")
        require(idle >= 7 * DAY, "dirty, idle less than 7d")
        archive.inventory(clone.path, clone.head)
        return "dirty, idle 7d, archive before reclaim"
    if clone.branch == clone.trunk:
        return "clean trunk"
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
    check_checkout(clone)
    return idle


def check_checkout(clone):
    require(clone.branch != "(detached)", "detached HEAD")
    require(clone.standalone(), "linked-worktrees")


def check_target(clone, local, target, reason, dry=True):
    if local != target:
        if dry and not has_object(clone, target):
            raise Refused(f"{reason}, fetch required to verify fast-forward")
        require(ancestor(clone, local, target), "unpushed or diverged trunk")


def latest_session(clone):
    raw = subprocess.check_output(["bash", Path(__file__).with_name("archive.sh"),
                                   "session", clone.path.name])
    epoch, agent, session_id, title, end = raw.decode().split("\0")
    require(not end, "invalid session metadata")
    return int(epoch), agent, session_id, title


def pack_stamp(folder):
    info = (folder / "objects.pack").lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns


def clean_archived(clone, key, fd, folder, recheck, metadata):
    stamp = pack_stamp(folder)
    record = archive.read_record(folder, folder.name)
    archive.verify(folder, record)
    # Use the verified work tree as Git's old side, including untracked
    # files. A two-tree checkout protects later edits and ignored collisions.
    # Keep the real index intact until Git succeeds.
    path = clone.path
    gitdir = path / ".git"
    with tempfile.TemporaryDirectory(dir=gitdir) as tmp:
        alternate = Path(tmp) / "index"
        archive.git(path, "read-tree", record["work"], index=alternate)
        archive.git(path, "update-index", "--refresh", index=alternate)
        expected = tuple(archive.tree(path, record[k]) for k in ("index", "work"))
        # Hash both trees before the final live probe. Keep a byte-level
        # guard on the real index across the gap until we acquire index.lock.
        index = gitdir / "index"
        with index.open("rb") as stream:
            original = archive.digest(stream)
        require(archive.inventory(path, clone.head) == expected, "source differs from archive")
        require(latest_session(clone) == metadata, "session changed")
        recheck()
        clone.verify_lock(key, fd)
        require(clone.head == record["head"] and clone.branch == record["branch"],
                "archive source changed")
        marker = gitdir / "index.lock"
        with marker.open("xb"):
            try:
                with index.open("rb") as stream:
                    require(archive.digest(stream) == original, "index changed")
                require(not clone.pinned() and not clone.owner() and clone.standalone()
                        and clone.checkout_id() == key, "checkout no longer available")
                require(archive.read_record(folder, folder.name) == record
                        and pack_stamp(folder) == stamp, "published archive changed")
                archive.git(path, "read-tree", "-m", "-u", record["work"], record["head"],
                            index=alternate)
                os.replace(alternate, index)
            finally:
                marker.unlink()
    return record


def maintain(clone, key, session, occupied, slug, dry, fresh, fd):
    idle = inspect_idle(clone, key, session, dry)
    if occupied:
        clone.observe(session, occupied=True, dry=dry)
        raise Refused("in use (process)")
    sync = fresh is not None
    if sync:
        require(clone.path.name in fresh, "mirror fetch unavailable")
    before = clone.fingerprint
    pr = None
    if slug and not clone.dirty and clone.branch != clone.trunk:
        pr = current_pr(slug, clone.branch)
    reason = reason_for(clone, pr, idle, dry, session)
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

    check_target(clone, local, target, reason, dry)
    if not clone.dirty and clone.branch == trunk and local == target:
        return "skipped", "trunk up to date"
    action = "refreshed" if not clone.dirty and clone.branch == trunk else "reclaimed"
    if dry:
        return action, reason

    def recheck(expected=before):
        current_idle = inspect_idle(clone, key, session, False)
        require(clone.fingerprint == expected and current_idle >= idle, "workspace activity changed")
        require(clone.git("rev-parse", "--verify", tracking).decode().strip() == target,
                "origin tracking ref not refreshed")
        require(clone.git("rev-parse", "--verify", ref).decode().strip() == local, "trunk changed")

    recheck()
    if clone.dirty:
        metadata = latest_session(clone)
        require(metadata[0] == session, "session changed")
        store = archive.archive_store(clone.path.parent)
        clone.archive_id = archive.save(store, clone, key, reason, *metadata[1:], fd=fd)
        folder = store / clone.archive_id
        record = clean_archived(clone, key, fd, folder, recheck, metadata)
        clone.inspect()
        require(clone.key == key and clone.branch == record["branch"]
                and clone.head == record["head"] and not clone.dirty, "changed during cleanup")
        clone.observe(sync=True)
        recheck(clone.fingerprint)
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
    # Never let inherited Git overrides redirect the archive or checkout.
    for name in list(os.environ):
        if name.startswith("GIT_") and name not in {
                "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_NO_REPLACE_OBJECTS",
                "GIT_NO_LAZY_FETCH", "GIT_ALLOW_PROTOCOL", "GIT_TERMINAL_PROMPT", "GIT_SSH_COMMAND"}:
            del os.environ[name]
    root = Path(root).resolve()
    dry = flag == "--dry-run"
    fresh = set(Path(flag).read_text().splitlines()) if mode == "sync" else None

    def worker(line):
        name, session, occupied = line.rstrip("\n").split("\t")
        clone = None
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
                result, reason = maintain(clone, key, int(session), occupied != "0",
                                          slug, dry, fresh, handle.fileno() if handle else None)
        except subprocess.CalledProcessError as error:
            operation = error.cmd[0]
            if operation == "git":
                operation += " " + error.cmd[error.cmd.index("-C") + 2]
            result, reason = "skipped", f"{operation} failed"
        except (Refused, OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError) as error:
            result, reason = "skipped", str(error)
        archive_id = getattr(clone, "archive_id", None)
        if archive_id:
            reason += f", archive {archive_id}, just restore {archive_id}"
        return name, result, reason, bool(archive_id or (dry and result == "reclaimed" and clone.dirty))

    lines = []
    counts = dict(reclaimed=0, refreshed=0, skipped=0, archived=0)
    preview = {"reclaimed": "would reclaim", "refreshed": "would refresh", "skipped": "skip"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for name, result, reason, archived in pool.map(worker, sys.stdin):
            counts[result] += 1
            counts["archived"] += archived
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
