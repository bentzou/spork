"""Verified, self-contained snapshots for Spork. Never reset the source."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

from lifecycle import Clone, Refused, lock, processes, require


def git(path, *args, index=None, **kwargs):
    env = os.environ.copy()
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", path, *args],
                          env=env, check=True, stdout=kwargs.pop("stdout", subprocess.PIPE),
                          **kwargs).stdout


def digest(stream):
    result = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        result.update(chunk)
    return result.hexdigest()


def tree(path, oid):
    files = {}
    for row in git(path, "ls-tree", "-rz", oid).split(b"\0")[:-1]:
        meta, name = row.split(b"\t", 1)
        mode, kind, blob = meta.split()
        require(kind == b"blob", "submodules or nested repositories unsupported")
        files[os.fsdecode(name)] = (mode, blob)
    return files


def contents(file):
    """Hash actual bytes, independent of Git's stat cache and clean filters."""
    info = file.lstat()
    if stat.S_ISLNK(info.st_mode):
        data = os.fsencode(os.readlink(file))
        return b"120000", hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest().encode()
    require(stat.S_ISREG(info.st_mode), f"unsupported file: {file}")
    result = hashlib.sha1(b"blob %d\0" % info.st_size)
    with file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return (b"100755" if info.st_mode & 0o100 else b"100644"), result.hexdigest().encode()


def check_repo(path):
    require(stat.S_ISREG((path / ".git/index").lstat().st_mode), "unsupported index file")
    links = path / ".git/worktrees"
    require(git(path, "worktree", "list", "--porcelain", "-z").count(b"\0\0") == 1
            and (not os.path.lexists(links) or not any(links.iterdir())),
            "linked worktrees")
    require(git(path, "rev-parse", "--is-shallow-repository") == b"false\n"
            and git(path, "rev-parse", "--show-object-format") == b"sha1\n"
            and not git(path, "replace", "-l") and not (path / ".git/info/grafts").exists(),
            "requires full SHA-1 history without replacements")
    require(not (path / ".git/info/sparse-checkout").exists(), "sparse checkout unsupported")
    require(all(line.startswith(b"H ") for line in
                git(path, "ls-files", "-v", "-z").split(b"\0")[:-1]),
            "unmerged, skip-worktree or assume-unchanged index")
    require(git(path, "diff", "--cached", "--raw", "-z", "--ita-invisible-in-index") ==
            git(path, "diff", "--cached", "--raw", "-z", "--ita-visible-in-index"),
            "intent-to-add index")


def check_inventory(path, files):
    # Git silently omits sockets, pipes and some nested repositories from
    # ls-files. Walk the non-ignored tree before trusting its inventory.
    ignored = git(path, "ls-files", "--others", "--ignored", "--exclude-standard",
                  "--directory", "-z").split(b"\0")[:-1]
    excluded = {os.fsdecode(name).rstrip("/") for name in ignored}
    pending = [path]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                file = Path(entry.path)
                name = str(file.relative_to(path))
                if name == ".git" or name in excluded:
                    continue
                require(entry.name != ".git", f"nested repository: {name}")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(file)
                else:
                    require(name in files, f"unsupported working file: {name}")


def working_files(path, head, tracked):
    base = tree(path, head)
    others = git(path, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0")[:-1]
    actual = {}
    for name in tracked.keys() | set(map(os.fsdecode, others)):
        file = path / name
        try:
            info = file.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISDIR(info.st_mode) and name in tracked:
            continue  # tracked file replaced by a directory
        require(file.parent.resolve() == file.parent, "symlink in path")
        actual[name] = contents(file)
    check_inventory(path, actual)
    for name in base.keys() - tracked.keys() - actual.keys():
        require(not os.path.lexists(path / name) or (path / name).is_dir(),
                f"ignored file replaces staged deletion: {name}")
    return actual


def inventory(path, head):
    """Read both trees without writing objects or refreshing the index."""
    check_repo(path)
    tracked = {}
    for row in git(path, "ls-files", "--stage", "-z").split(b"\0")[:-1]:
        meta, name = row.split(b"\t", 1)
        mode, blob, stage = meta.split()
        require(stage == b"0" and mode in (b"100644", b"100755", b"120000"),
                "unsupported index entry")
        tracked[os.fsdecode(name)] = (mode, blob)
    return tracked, working_files(path, head, tracked)


def snapshot(path, head):
    check_repo(path)
    index = git(path, "write-tree").decode().strip()
    actual = working_files(path, head, tree(path, index))
    with tempfile.TemporaryDirectory(dir=path / ".git") as tmp:
        alternate = Path(tmp) / "index"
        git(path, "read-tree", index, index=alternate)
        git(path, "add", "-A", index=alternate)
        work = git(path, "write-tree", index=alternate).decode().strip()
    require(tree(path, work) == actual, "working files changed or Git transformed content")
    return dict(head=head, index=index, work=work)


def roots(record):
    return [record[key] for key in ("head", "index", "work")]


def unpack(path, folder, record):
    with (folder / "objects.pack").open("rb") as stream:
        require(digest(stream) == record["sha256"], "archive checksum mismatch")
        stream.seek(0)
        git(path, "index-pack", "--stdin", "--strict", stdin=stream)


def verify(folder, record):
    # No source, mirror, remote, or alternates are available to this rehearsal.
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        path = Path(tmp)
        git(path, "init", "-q", "--template=", "--object-format=sha1")
        unpack(path, folder, record)
        git(path, "fsck", "--full", "--no-dangling", *roots(record))
        git(path, "update-ref", "HEAD", record["head"])
        git(path, "read-tree", "-u", "--reset", record["work"])
        git(path, "read-tree", record["index"])
        require(roots(snapshot(path, record["head"])) == roots(record),
                "archive did not round trip")
        return set().union(*(tree(path, oid) for oid in roots(record)))


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_record(folder, archive_id):
    require(not folder.is_symlink() and folder.is_dir(), "invalid archive directory")
    for name in ("manifest.json", "objects.pack"):
        require(stat.S_ISREG((folder / name).lstat().st_mode), "invalid archive file")
    data = (folder / "manifest.json").read_bytes()
    require(hashlib.sha256(data).hexdigest() == archive_id, "corrupt manifest")
    record = json.loads(data)
    require(record["version"] == 1 and all(re.fullmatch("[0-9a-f]{40}", oid)
                                            for oid in roots(record)), "invalid manifest")
    return record


def origin_id():
    return hashlib.sha256(os.fsencode(os.environ["ORIGIN_URL"])).hexdigest()


def match_source(clone, key, record, fd=9):
    clone.verify_lock(key, fd)
    clone.check("archive", key, dry=True)
    require(record["clone"] == clone.path.name and record["origin"] == origin_id()
            and clone.branch == record["branch"]
            and roots(snapshot(clone.path, clone.head)) == roots(record),
            "source differs from archive")


def save(store, clone, key, reason, agent, session, title, fd=9):
    clone.verify_lock(key, fd)
    clone.check("archive", key, dry=True)
    branch = clone.branch
    require(branch != "(detached)" and reason.strip(), "need a named branch and reason")
    state = snapshot(clone.path, clone.head)
    with tempfile.TemporaryDirectory(dir=store, prefix=".writing-") as tmp:
        folder = Path(tmp)
        with (folder / "objects.pack").open("w+b") as stream:
            git(clone.path, "pack-objects", "--stdout", "--revs",
                input=("\n".join(roots(state)) + "\n").encode(), stdout=stream)
            os.fsync(stream.fileno())
            stream.seek(0)
            record = dict(state, version=1, clone=clone.path.name, branch=branch,
                          origin=origin_id(),
                          timestamp=time.time_ns(), reason=reason, agent=agent,
                          session=session, title=title, sha256=digest(stream))
        data = json.dumps(record, sort_keys=True).encode()
        archive_id = hashlib.sha256(data).hexdigest()
        with (folder / "manifest.json").open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        verify(folder, read_record(folder, archive_id))
        sync_dir(folder)
        match_source(clone, key, record, fd)
        target = store / archive_id
        require(not os.path.lexists(target), "archive already exists")
        folder.rename(target)
        sync_dir(store)
    return archive_id


def records(store, strict=False):
    rows = []
    for folder in store.iterdir():
        if re.fullmatch("[a-f0-9]{64}", folder.name):
            try:
                rows.append((folder.name, read_record(folder, folder.name)))
            except (OSError, ValueError, Refused, KeyError, TypeError) as error:
                if strict:
                    raise Refused(f"cannot determine newest archive, use an exact ID: {error}")
                print(f"{folder.name}: {error}", file=sys.stderr)
    return sorted(rows, key=lambda pair: pair[1]["timestamp"], reverse=True)


def preflight(clone, paths):
    path = clone.path
    check_repo(path)
    current = tree(path, clone.head)
    check_inventory(path, current)
    require(all(contents(path / name) == entry for name, entry in current.items()),
            "target differs from HEAD")
    # Check even ignored files. read-tree handles tracked removals and refuses
    # local edits, but a path needed only by the index must be protected too.
    for name in paths - current.keys():
        file = path / name
        require(not os.path.lexists(file) and file.parent.resolve() == file.parent
                and all(p.is_dir() or not os.path.lexists(p) for p in file.parents),
                f"path collision: {name}")


def branch_taken(refs, ref):
    return any(old == ref or old.startswith(ref + "/") or ref.startswith(old + "/")
               for old in refs)


def restore(root, folder, record, names):
    require(record["origin"] == origin_id(),
            "archive belongs to a different origin")
    paths = verify(folder, record)
    owner = str(os.getpid())
    for name in names:
        clone = Clone(root, name)
        path = clone.path
        clone.mutex.parent.mkdir(parents=True, exist_ok=True)
        with clone.mutex.open("a") as handle:
            try:
                lock(handle.fileno(), "restoring")
                key = clone.checkout_id()
                clone.check("claim", key)
                clone.take(owner, "restore")
            except (Refused, OSError, subprocess.SubprocessError, ValueError) as error:
                print(f"skipping {name}: {error}", file=sys.stderr)
                continue
            try:
                try:
                    preflight(clone, paths)
                except Refused as error:
                    print(f"skipping {name}: {error}", file=sys.stderr)
                    continue
                branch = record["branch"]
                refs = git(path, "for-each-ref", "--format=%(refname)", "refs/heads").decode().splitlines()
                if branch_taken(refs, "refs/heads/" + branch):
                    branch = "spork-restore-" + folder.name[:16]
                ref = "refs/heads/" + branch
                if branch_taken(refs, ref):
                    print(f"skipping {name}: branch already exists: {branch}", file=sys.stderr)
                    continue
                unpack(path, folder, record)
                require(not any(Path(cwd) == path or path in Path(cwd).parents
                                for _, cwd, _ in processes()), "target became occupied")
                before = clone.head
                clone.inspect()
                require(clone.ready and clone.key == key and clone.head == before
                        and not clone.pinned() and clone.owner() == owner, "target changed")
                check_repo(path)
                git(path, "update-index", "--refresh")
                git(path, "update-ref", ref, record["head"], "")
                git(path, "read-tree", "-m", "-u", before, record["work"])
                git(path, "read-tree", record["index"])
                git(path, "symbolic-ref", "HEAD", ref)
                clone.inspect()
                require(clone.key == key and clone.branch == branch
                        and roots(snapshot(path, clone.head)) == roots(record), "restore mismatch")
                clone.observe(occupied=True)
                print(f"Restored {folder.name} in {path} on {branch}")
                return
            finally:
                if clone.owner() == owner:
                    clone.remove_claim()
    raise Refused("no available compatible clone")


def archive_store(root):
    local = root / ".spork.local"
    store = local / "archives"
    store.mkdir(mode=0o700, exist_ok=True)
    require(not local.is_symlink() and not store.is_symlink() and store.is_dir()
            and store.stat().st_uid == os.getuid() and not store.stat().st_mode & 0o077,
            "archives must be a private directory")
    sync_dir(local)
    return store


def main(root, action, *args):
    os.umask(0o077)
    for key in list(os.environ):
        if key.startswith("GIT_") and key not in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"):
            del os.environ[key]
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    root = Path(root).resolve()
    store = archive_store(root)
    if action == "save":
        name, key, *metadata = args
        print(save(store, Clone(root, name), json.loads(key), *metadata))
    elif action == "match":
        name, key, archive_id = args
        require(re.fullmatch("[0-9a-f]{64}", archive_id), "expected archive ID")
        folder = store / archive_id
        record = read_record(folder, archive_id)
        verify(folder, record)
        match_source(Clone(root, name), json.loads(key), record)
    elif action == "list":
        for archive_id, row in records(store):
            stamp = datetime.fromtimestamp(row["timestamp"] / 1e9, timezone.utc).isoformat()
            fields = [row[k] for k in ("clone", "branch", "head", "reason", "agent", "session", "title")]
            print(archive_id, stamp, *(json.dumps(field) for field in fields))
    elif action == "restore":
        selector, *names = args
        if re.fullmatch("[0-9a-f]{64}", selector):
            folder = store / selector
            return restore(root, folder, read_record(folder, selector), names)
        for archive_id, record in records(store, strict=True):
            if selector == record["clone"]:
                return restore(root, store / archive_id, record, names)
        raise Refused(f"archive not found: {selector}")
    else:
        raise Refused("unknown archive operation")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (Refused, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"archive: {error}")
