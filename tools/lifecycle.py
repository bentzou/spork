"""Clone policy and coordination. Called through lifecycle() in _lib.sh."""
from contextlib import nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


class Refused(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def lock(fd, operation):
    # The calling shell retains the same open file description through all
    # its steps. Never unlink lock files (even on crash or after a reboot).
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refused("busy")
    if not operation:
        return
    os.ftruncate(fd, 0)
    os.write(fd, operation.encode())


def busy(file):
    try:
        with file.open() as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return stream.read() or "busy"
    except FileNotFoundError:
        pass
    return ""


def atomic_write(file, data):
    file.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=file.parent, mode="w", delete=False) as out:
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, file)


def start_time(pid):
    require(re.fullmatch("[1-9][0-9]*", pid), "invalid claim PID")
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return None
    value = subprocess.check_output(["ps", "-o", "lstart=", "-p", pid], text=True).strip()
    require(value and "\n" not in value, "unknown process identity")
    return value


def processes():
    """All current-user cwds, including servers outside the shell watch list."""
    table = subprocess.check_output(["ps", "-axo", "pid=,uid=,stat=,comm="], text=True)
    require(table.strip(), "empty process table")
    watched = set(os.environ["SPORK_LIVE_COMMANDS"].split())
    watched.update("sh bash zsh fish claude codex node bun deno python python3 ruby java".split())
    expected = {}
    for line in table.splitlines():
        pid, uid, state, cmd = line.split(None, 3)
        cmd = os.path.basename(cmd).lstrip("-")
        if int(uid) == os.getuid() and not state.startswith("Z") and cmd in watched:
            expected[pid] = cmd
    output = subprocess.check_output(
        ["lsof", "-a", "-u", str(os.getuid()), "-d", "cwd", "-Fpcn"], text=True)
    rows = []
    paths = {}
    pid = cmd = None
    for line in output.splitlines():
        if line.startswith("p"):
            require(pid is None and line[1:].isdigit(), "missing cwd")
            pid = line[1:]
        elif line.startswith("c"):
            cmd = line[1:]
        elif line.startswith("n"):
            require(pid and cmd and line.startswith("n/") and "\t" not in line,
                    "ambiguous cwd")
            cwd = line[1:]
            if cwd not in paths:
                paths[cwd] = os.path.realpath(cwd)
            rows.append((expected.pop(pid, cmd), paths[cwd], pid))
            pid = cmd = None
        else:
            require(line == "fcwd", "invalid process record")
    require(rows and not pid, "incomplete process detection")
    for missing in expected:
        require(start_time(missing) is None, "missing live process cwd")
    return rows


def identity(path):
    require(not path.is_symlink() and path.is_dir(), "invalid clone")
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, getattr(stat, "st_birthtime", None)]


class Clone:
    def __init__(self, root, name):
        require(name and not name.startswith(".") and "/" not in name
                and not any(c in name for c in "\n\t\r"), "invalid clone name")
        self.path = root / name
        self.runtime = root / ".spork.local/runtime"
        self.claim = self.runtime / "claims" / name
        self.pin = self.runtime / "pins" / name
        self.activity = self.runtime / "activity" / name
        self.mutex = self.runtime / "locks" / name
        self.trunk = os.environ["TRUNK_BRANCH"]

    def git(self, *args):
        return subprocess.check_output(["git", "--no-optional-locks", "-C", self.path, *args])

    def checkout_id(self):
        # A linked checkout must never masquerade as an independent pool slot.
        return [identity(self.path), identity(self.path / ".git")]

    def verify_lock(self, key):
        require(os.path.samestat(os.fstat(9), self.mutex.stat()), "wrong lock")
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(self.checkout_id() == key, "clone replaced")

    def inspect(self):
        key = self.checkout_id()
        gitdir = self.path / ".git"
        top, common = self.git("rev-parse", "--show-toplevel", "--git-common-dir").decode().splitlines()
        require(Path(top) == self.path and (self.path / common).resolve() == gitdir,
                "worktree identity mismatch")
        require(self.git("config", "--get-all", "remote.origin.url").decode()
                == os.environ["ORIGIN_URL"] + "\n", "wrong origin")
        for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START",
                       "rebase-apply", "rebase-merge", "sequencer", "index.lock"):
            require(not os.path.lexists(gitdir / marker), "Git operation in progress")
        lines = self.git("status", "--porcelain=v2", "--branch", "--untracked-files=all",
                         "--ignore-submodules=none", "-z").split(b"\0")
        headers = {}
        changes = hashlib.sha256()
        dirty = False
        entries = iter(filter(None, lines))
        for line in entries:
            if line.startswith(b"# "):
                field, value = line[2:].split(b" ", 1)
                headers[field.decode()] = value.decode()
                continue
            dirty = True
            changes.update(line)
            # Include repeated edits to the same already-dirty file.
            fields = {b"1": 8, b"2": 9, b"u": 10, b"?": 1}
            parts = line.split(b" ", fields[line[:1]])
            if line.startswith(b"2 "):
                changes.update(next(entries, b""))
            try:
                stat = (self.path / os.fsdecode(parts[-1])).lstat()
                changes.update(str((stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)).encode())
            except FileNotFoundError:
                pass
        head = headers["branch.oid"]
        branch = headers["branch.head"]
        require(head and branch and self.checkout_id() == key, "clone changed")
        self.key, self.branch, self.head, self.dirty = key, branch, head, dirty
        self.ready = (branch == self.trunk and not dirty and head != "(initial)"
                      and ("branch.upstream" not in headers or headers.get("branch.ab") == "+0 -0"))
        self.fingerprint = [branch, head, changes.hexdigest()]

    def owner(self):
        try:
            self.claim.lstat()
        except FileNotFoundError:
            return None
        require(not self.claim.is_symlink(), "ambiguous claim")
        pid = (self.claim / "pid").read_text().strip()
        current = start_time(pid)
        if current is None:
            return None
        marker = self.claim / "start"
        if marker.exists():
            recorded = marker.read_text().strip()
            require(recorded, "unknown claim start")
            if current != recorded:
                return None
        return pid

    def observe(self, session=0, occupied=False, sync=False, dry=False):
        now = int(time.time())
        try:
            record = json.loads(self.activity.read_text())
        except FileNotFoundError:
            record = {}
        previous = record.copy()
        self.has_baseline = record.get("identity") == self.key
        if not self.has_baseline:
            record = dict(identity=self.key, baseline=now, workspace=0, session=0)
        epochs = [record[k] for k in ("baseline", "workspace", "session")]
        require(all(type(t) is int and 0 <= t <= now for t in epochs)
                and record["baseline"] > 0 and 0 <= session <= now, "unknown age")
        if occupied or (not sync and record.get("state", self.fingerprint) != self.fingerprint):
            record["workspace"] = now
        record["state"] = self.fingerprint
        record["session"] = max(record["session"], session)
        if not dry and record != previous:
            atomic_write(self.activity, record)
        return now - max(record[k] for k in ("baseline", "workspace", "session"))

    def pinned(self):
        try:
            self.pin.lstat()
        except FileNotFoundError:
            return False
        return True

    def check(self, action, expected=None, dry=False, session=0):
        # Probe processes before the final Git/claim/pin checks. Cached status
        # observations never authorize a mutation.
        rows = processes()
        occupied = any(Path(cwd) == self.path or self.path in Path(cwd).parents
                       for _, cwd, _ in rows)
        self.inspect()
        if expected:
            require(self.key == expected, "clone replaced")
        live = self.owner()
        age = self.observe(session, bool(live or occupied), dry=dry)
        require(not self.pinned(), "pinned")
        require(not live, "in use (claim)")
        require(not occupied, "in use (process)")
        require(self.head != "(initial)", "unborn HEAD")
        if action in ("claim", "pick"):
            require(self.ready, "not ready")
        if action == "pull":
            require(self.branch == self.trunk and not self.dirty, "not clean trunk")
        return age

    def standalone(self):
        checkouts = self.git("worktree", "list", "--porcelain", "-z")
        links = self.path / ".git/worktrees"
        return checkouts.count(b"\0\0") == 1 and (not links.exists() or not any(links.iterdir()))

    def reclaim_plan(self, key, session, minimum_idle):
        """Advisory only. Repeat under lock on both sides of a future snapshot."""
        age = self.check("policy", key, dry=True, session=session)
        reason = "recent" if age < minimum_idle else "snapshot-required"
        if not self.has_baseline:
            reason = "unknown-age"
        if not self.standalone():
            reason = "linked-worktrees"
        return dict(reason=reason, identity=key, head=self.head,
                    state=self.fingerprint, idle_seconds=age)

    def remove_claim(self):
        # Rename out of the reader namespace first. An interrupted removal
        # leaves at most a hidden directory, never a half-published claim.
        with tempfile.TemporaryDirectory(dir=self.claim.parent) as tmp:
            self.claim.rename(Path(tmp) / "old")

    def take(self, pid, agent):
        started = start_time(pid)
        require(started, "owner exited")
        self.claim.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(dir=self.claim.parent, prefix=".claim-"))
        try:
            for field, value in (("pid", pid), ("start", started), ("agent", agent)):
                (tmp / field).write_text(value + "\n")
            require(start_time(pid) == started and not self.owner() and not self.pinned()
                    and self.checkout_id() == self.key, "claim changed")
            self.observe(int(time.time()))
            if self.claim.exists():
                self.remove_claim()
            tmp.rename(self.claim)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)


def main(root, action, *args):
    root = Path(root).resolve()
    if action == "global":
        lock(8, "syncing")
        return
    if action == "syncing":
        return 0 if busy(root / ".spork.local/runtime/sync.flock") else 1
    if action == "processes":
        for row in processes():
            print(*row, sep="\t")
        return
    name, *args = args
    clone = Clone(root, name)
    if action == "status":
        operation = busy(clone.mutex)
        if operation:
            print(operation)
            return
    key = clone.checkout_id()
    if action == "begin":
        lock(9, args[0])
        print(json.dumps(key))
        return
    if action in ("fetch", "pull", "clean", "tunnels", "synced", "reclaim-plan"):
        clone.verify_lock(json.loads(args.pop(0)))
        if action == "reclaim-plan":
            print(json.dumps(clone.reclaim_plan(key, int(args[0]), int(args[1]))))
            return
        if action in ("tunnels", "synced"):
            clone.inspect()
            require(clone.key == key, "clone replaced")
            if action == "synced":
                require(clone.head == args[0] and clone.branch == clone.trunk
                        and not clone.dirty, "changed during sync")
                clone.observe(sync=True)
            else:
                require(not clone.owner() and not clone.pinned(), "claimed or pinned")
            return
        clone.check(action, key)
        if action == "fetch" and args == ["mirror"]:
            require(not clone.dirty and clone.branch != "(detached)", "dirty or detached")
            require(clone.standalone(), "linked-worktrees")
            require(clone.git("config", "--get-all", "remote.mirror.fetch").strip()
                    == b"+refs/heads/*:refs/remotes/origin/*", "unsafe mirror refspec")
            mirror = clone.git("config", "--get-all", "remote.mirror.url").decode().splitlines()
            require(len(mirror) == 1 and Path(mirror[0]).resolve() == clone.runtime / "mirror.git",
                    "wrong mirror")
        if action == "clean":
            force, stage, base, target = args
            current = clone.git("rev-parse", "--verify", f"{base}^{{commit}}").decode().strip()
            require(current == target, "clean target changed")
            if stage == "clean":
                require(clone.head == target, "HEAD changed after reset")
            require(force == "1" or not clone.dirty, "new uncommitted work")
            if stage != "checkout":
                require(clone.branch == clone.trunk, "branch changed")
            if stage == "checkout" and clone.branch != clone.trunk and force != "1":
                ahead = clone.git("rev-list", "--count", f"{base}..refs/heads/{clone.trunk}")
                require(int(ahead) == 0, "unpushed trunk")
        return
    dry = action in ("policy", "pick")
    if dry:
        # No lock file yet means no previous observation. This is advisory
        # only. Any eventual executor must lock and obtain a new decision.
        stream = clone.mutex.open() if clone.mutex.exists() else nullcontext()
    else:
        clone.mutex.parent.mkdir(parents=True, exist_ok=True)
        stream = clone.mutex.open("a")
    with stream as handle:
        if handle:
            lock(handle.fileno(), "" if dry else "busy")
        if action == "status":
            clone.inspect()
            live = clone.owner()
            clone.observe(int(args[0]), bool(live) or args[1] == "1")
            if clone.pinned():
                print("pinned")
            elif live:
                print("in use")
        elif action in ("pin", "unpin"):
            clone.inspect()
            require(clone.key == key, "clone replaced")
            if action == "pin":
                clone.pin.parent.mkdir(parents=True, exist_ok=True)
                if not clone.pinned():
                    clone.pin.touch(exist_ok=False)
                print(f"{name}: pinned")
            else:
                clone.pin.unlink(missing_ok=True)
                print(f"{name}: unpinned")
        elif action == "release":
            if not os.path.lexists(clone.claim):
                return
            clone.inspect()
            require(clone.key == key and clone.owner() in (None, args[0]), "different owner")
            clone.observe(int(time.time()))
            clone.remove_claim()
        elif action in ("claim", "target", "pick"):
            clone.check(action, key, dry=action == "pick")
            if action != "pick":
                clone.take(*args)
        elif action == "policy":
            print(json.dumps(clone.reclaim_plan(key, int(args[0]), int(args[1]))))
        else:
            raise Refused("unknown operation")


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except (Refused, OSError, subprocess.SubprocessError, ValueError, OverflowError,
            KeyError, TypeError, AttributeError, IndexError) as error:
        if sys.argv[2] in ("policy", "reclaim-plan"):
            print(json.dumps(dict(reason=str(error))))
        else:
            print(f"clone {sys.argv[3] if len(sys.argv) > 3 else sys.argv[2]}: {error}", file=sys.stderr)
        sys.exit(1)
