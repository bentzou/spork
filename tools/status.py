"""Read one checkout without creating a mutex, refreshing the index or recording activity."""
from pathlib import Path
import subprocess
import sys

from lifecycle import Clone, Refused, busy
from reclaim import check_checkout, check_target, reason_for


def cached_pr(clone):
    try:
        rows = (clone.runtime / "pr-map").read_text().splitlines()
    except FileNotFoundError:
        return None
    for row in rows:
        fields = row.split("\t")
        if fields[0] == clone.branch and len(fields) >= 4:
            return dict(number=int(fields[1]), state=fields[2].upper(), headRefOid=fields[3],
                        closedAt=fields[4] if len(fields) > 4 else "")
    return None


def verdict(clone, session, occupied):
    clone.inspect()
    live = clone.owner()
    if live or occupied == "1":
        return "in use", "pinned" if clone.pinned() else ""
    if clone.pinned():
        return "pinned", "manual pin"
    if occupied == "?":
        return "unknown", "process check unavailable"
    if clone.head == "(initial)":
        return "parked", "unborn HEAD"
    age = clone.observe(session, dry=True)
    if clone.ready:
        return "open", ""
    if clone.branch == clone.trunk and not clone.dirty:
        if clone.divergence.startswith("+0 -"):
            return "pull", "behind upstream"
        if clone.divergence.endswith(" -0"):
            return "push", "ahead of upstream"
        return "parked", "diverged or missing upstream"

    try:
        check_checkout(clone)
        pr = cached_pr(clone)
        reason = reason_for(clone, pr, age)
        local = clone.git("rev-parse", "--verify", f"refs/heads/{clone.trunk}").decode().strip()
        target = clone.git("rev-parse", "--verify", f"refs/remotes/origin/{clone.trunk}").decode().strip()
        check_target(clone, local, target, reason)
    except Refused as exc:
        return "parked", str(exc)
    except subprocess.CalledProcessError:
        return "parked", "unknown trunk"
    merged = reason.startswith("merged PR")
    return ("merged" if merged else "reclaimable"), reason


def linked(clone, occupied):
    common = clone.git("rev-parse", "--git-common-dir").decode().strip()
    parent = (clone.path / common).resolve().parent.name
    clone.branch = clone.git("rev-parse", "--abbrev-ref", "HEAD").decode().strip()
    clone.head = clone.git("rev-parse", "HEAD").decode().strip()
    if occupied == "1":
        return "in use", "", parent
    dirty = clone.git("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")
    if dirty:
        return "parked", "dirty working tree", parent
    pr = cached_pr(clone)
    if pr and pr["state"] == "MERGED" and pr["headRefOid"] == clone.head:
        return "merged", "", parent
    return "linked", "", parent


def stamp(file):
    try:
        stat = file.stat()
        return stat.st_ino, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def probe(clone, session, occupied):
    if clone.path.joinpath(".git").is_file():
        return linked(clone, occupied)
    # Observe both sides of the Git read. A complete sync can start and finish
    # between probes, including the very first sync before a mutex exists.
    before = stamp(clone.mutex)
    operation = busy(clone.mutex)
    if not operation:
        try:
            state, reason = verdict(clone, session, occupied)
        except Refused as exc:
            state, reason = "unknown", str(exc)
        except subprocess.CalledProcessError:
            state, reason = "broken", "Git unavailable"
        operation = busy(clone.mutex)
        if not operation and stamp(clone.mutex) == before:
            return state, reason, ""
    if not hasattr(clone, "branch"):
        # A symbolic ref is useful context even when reading the index is unsafe.
        try:
            clone.branch = clone.git("symbolic-ref", "--short", "HEAD").decode().strip()
        except subprocess.CalledProcessError:
            pass
    if operation in ("reclaiming", "busy") and busy(clone.runtime / "sync.flock"):
        operation = "syncing"
    return operation or "syncing", "", ""


if __name__ == "__main__":
    root, name, epoch, occupied = sys.argv[1:]
    clone = Clone(Path(root).resolve(), name)
    try:
        state, reason, parent = probe(clone, int(epoch), occupied)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        state, reason, parent = "unknown", "invalid metadata", ""
    branch = getattr(clone, "branch", "?")
    print("HEAD" if branch == "(detached)" else branch, state, reason, parent, sep="\n")
