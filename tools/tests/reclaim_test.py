"""Only disposable clones, a file origin and a scripted GitHub response."""
import json
import os
from pathlib import Path
import shutil
import time
import unittest
from datetime import datetime, timezone

if __package__:
    from .lifecycle_test import Workspace
else:
    from lifecycle_test import Workspace


class ReclaimTest(Workspace):
    def setUp(self):
        super().setUp()
        shutil.copy(self.tools.parent / "examples/justfile.example", self.root / "justfile")
        self.origin = self.root / ".origin.git"
        self.git("clone", "-q", "--bare", ".", self.origin)
        self.url = "https://github.com/fixture/example.git"
        self.git("remote", "set-url", "origin", self.url)
        self.git("config", f"url.{self.origin}.insteadOf", self.url)
        self.env.update(PATH=f"{self.root}:{os.environ['PATH']}", GIT_ALLOW_PROTOCOL="file")
        (self.runtime.parent / "config").write_text(f"ORIGIN_URL={self.url}\nTRUNK_BRANCH=main\n")
        stub = self.root / "gh"
        stub.write_text('#!/bin/sh\ncat "$PWD/response"\n')
        stub.chmod(0o755)
        self.response = self.root / "response"
        self.response.write_text("[]")
        self.git("switch", "-qc", "topic")
        self.git("commit", "--allow-empty", "-qm", "local")
        self.head = self.git("rev-parse", "HEAD").decode().strip()

    def just(self, *args):
        proc = self.start("just", *args)
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        return out

    def pr(self, state="MERGED", oid=None, hours=48):
        closed = datetime.fromtimestamp(time.time() - hours * 3600, timezone.utc)
        row = dict(number=42, state=state, headRefName="topic", headRefOid=oid or self.head,
                   closedAt=closed.isoformat(), isCrossRepository=False)
        self.response.write_text(json.dumps([row]))
        return row

    def idle(self, hours):
        self.observe()
        data = json.loads(self.activity.read_text())
        data.update(baseline=int(time.time()) - hours * 3600, session=0, workspace=0)
        self.activity.write_text(json.dumps(data))

    def test_status_shares_dry_run_policy_with_matching_refs(self):
        self.git("update-ref", "refs/remotes/origin/main", "main")
        for state, hours, expected in [
            ("MERGED", 0, "merged PR #42"), ("CLOSED", 23, "idle less than 24h"),
            ("CLOSED", 25, "closed PR #42, idle 24h"), ("OPEN", 167, "idle less than 7d"),
            ("OPEN", 169, "open PR, idle 7d")
        ]:
            self.idle(hours)
            pr = self.pr(state)
            (self.runtime / "pr-map").write_text(
                f"topic\t42\t{state.lower()}\t{self.head}\t{pr['closedAt']}\n")
            preview = self.just("reclaim", "--dry-run")
            status = self.just("status")
            self.assertIn(expected, preview)
            self.assertIn(expected, status)
            self.assertEqual("would reclaim" in preview, "1 reclaimable" in status)
        self.git("branch", "-f", "main", "topic")
        for output in (self.just("reclaim", "--dry-run"), self.just("status")):
            self.assertIn("unpushed or diverged trunk", output)

    def test_dry_run_pin_and_merged_ancestor(self):
        self.git("commit", "--allow-empty", "-qm", "PR tip")
        self.pr(oid=self.git("rev-parse", "HEAD").decode().strip())
        self.git("reset", "--soft", "HEAD^")
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for base in
                    [self.runtime.parent, self.path] for p in base.rglob("*") if p.is_file()}
        self.runtime.rmdir()
        before = snapshot()
        self.assertIn("would reclaim (merged PR #42)", self.just("reclaim", "--dry-run"))
        self.assertEqual(snapshot(), before)
        self.assertFalse(self.runtime.exists())
        self.just("pin", "p1")
        self.assertIn("pinned", self.just("reclaim"))
        self.just("unpin", "p1")
        self.assertIn("reclaimed=1", self.just("reclaim"))
        self.assertEqual(self.git("branch", "--show-current"), b"main\n")
        self.assertEqual(self.git("rev-parse", "topic").decode().strip(), self.head)
        self.assertIn("p1: reclaimed (merged PR #42)", self.just("status"))

    def test_squash_head_only_available_from_pull_ref(self):
        seed = self.root / ".seed"
        self.git("clone", "-q", self.path, seed)
        self.git("-C", seed, "commit", "-qm", "PR tip", "--allow-empty")
        self.git("-C", self.origin, "fetch", "-q", seed, "topic:refs/pull/42/head")
        self.pr(oid=self.git("-C", seed, "rev-parse", "HEAD").decode().strip())
        self.assertIn("fetch required", self.just("reclaim", "--dry-run"))
        self.assertIn("reclaimed=1", self.just("reclaim"))

    def test_stale_reused_and_unavailable(self):
        (self.runtime / "pr-map").write_text(f"topic\t42\tmerged\t{self.head}\n")
        old = self.pr(oid=self.git("rev-parse", "main").decode().strip())
        self.assertIn("reused branch", self.just("reclaim"))
        self.response.write_text(json.dumps([dict(old, headRefOid=self.head),
                                             dict(old, state="OPEN", number=56)]))
        self.assertIn("open PR", self.just("reclaim"))
        self.response.unlink()
        self.assertIn("verification unavailable", self.just("reclaim"))
        self.assertEqual(self.git("branch", "--show-current"), b"topic\n")

    def test_closed_requires_both_clocks(self):
        self.idle(23)
        self.pr("CLOSED")
        self.assertIn("idle less than 24h", self.just("reclaim"))
        self.idle(25)
        self.pr("CLOSED", hours=23)
        self.assertIn("closed less than 24h", self.just("reclaim"))
        self.pr("CLOSED")
        self.assertIn("reclaimed=1", self.just("reclaim"))

    def test_exhaustion_retries_and_keeps_local_commit(self):
        self.idle(167)
        self.tool("claim.sh", self.pid, ok=False)
        self.idle(169)
        self.assertEqual(self.tool("claim.sh", self.pid).strip(), str(self.path))
        self.assertEqual(self.git("rev-parse", "topic").decode().strip(), self.head)
        self.assertEqual((self.claim / "pid").read_text().strip(), self.pid)

    def test_sync_without_mirror_reports_reclamation(self):
        self.pr()
        self.tool("sync-bg.sh")
        self.assertIn("0 updated · 1 reclaimed", self.just("status"))

    def test_background_reclaims_inactive_branch(self):
        self.background_reclaim(False)

    def test_background_archives_dirty_branch(self):
        self.background_reclaim(True)

    def background_reclaim(self, dirty):
        self.git("remote", "set-url", "origin", self.origin)
        (self.runtime.parent / "config").write_text(f"ORIGIN_URL={self.origin}\nTRUNK_BRANCH=main\n")
        mirror = self.runtime / "mirror.git"
        self.git("clone", "--mirror", self.origin, mirror)
        self.git("remote", "add", "mirror", mirror)
        self.git("config", "remote.mirror.fetch", "+refs/heads/*:refs/remotes/origin/*")
        if dirty:
            (self.path / "draft").write_text("save")
        self.idle(169)
        self.tool("sync-bg.sh")
        self.assertIn(f"{int(dirty)} archived", self.just("status"))
        self.assertIn("reclaimed=1", (self.runtime / "sync.log").read_text())
        self.assertIn("0 updated · 1 reclaimed", self.just("status"))
        self.assertEqual(self.git("branch", "--show-current"), b"main\n")
        self.assertEqual(self.git("rev-parse", "topic").decode().strip(), self.head)

    def test_guard_after_fetch_and_after_switch(self):
        self.pr()
        hooks = self.path / ".git/hooks"
        hooks.mkdir(exist_ok=True)
        self.git("config", "core.hooksPath", hooks)
        self.pin.parent.mkdir()
        hook = hooks / "reference-transaction"
        hook.write_text(f"#!/bin/sh\ntouch '{self.pin}'\n")
        hook.chmod(0o755)
        self.assertIn("pinned", self.just("reclaim"))
        self.assertEqual(self.git("branch", "--show-current"), b"topic\n")
        hook.unlink()
        self.pin.unlink()
        self.git("-C", self.origin, "fetch", "-q", self.path, "topic:main")
        hook = hooks / "post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch '{self.pin}'\n")
        hook.chmod(0o755)
        self.assertIn("pinned", self.just("reclaim"))
        self.assertNotEqual(self.git("rev-parse", "main"), self.git("rev-parse", "topic"))

    def test_refresh_preserves_ignored_files(self):
        self.git("switch", "-q", "main")
        self.git("switch", "-qc", "remote")
        file = self.path / "keep"
        file.write_text("upstream")
        self.git("add", "keep")
        self.git("commit", "-qm", "upstream")
        self.git("-C", self.origin, "fetch", "-q", self.path, "remote:main")
        self.git("switch", "-q", "main")
        (self.path / ".git/info/exclude").write_text("keep\n")
        file.write_text("ignored")
        self.assertIn("skipped=1", self.just("reclaim"))
        self.assertEqual(file.read_text(), "ignored")

    def test_dirty_round_trip_and_merged_age_floor(self):
        self.git("update-ref", "refs/remotes/origin/main", "main")
        (self.path / "deleted").write_text("local only")
        self.git("add", ".")
        self.git("commit", "-qm", "unpublished")
        self.pr(oid=self.git("rev-parse", "HEAD").decode().strip())
        (self.path / "deleted").unlink()
        file = self.path / "script"
        file.write_text("staged")
        self.git("add", "script")
        file.write_text("modified")
        file.chmod(0o755)
        (self.path / "binary").write_bytes(b"\x00\xff")
        (self.path / "link").symlink_to("script")
        (self.path / ".git/info/exclude").write_text("cache\n")
        (self.path / "cache").write_text("ignored")
        store = self.runtime.parent / "archives"
        self.assertIn("unknown idle age", self.just("reclaim"))
        self.idle(167)
        self.assertIn("idle less than 7d", self.just("reclaim"))
        self.idle(168)
        self.just("pin", "p1")
        self.assertIn("pinned", self.just("reclaim"))
        self.just("unpin", "p1")
        before = self.git("status", "--porcelain")
        head = self.git("rev-parse", "HEAD")
        index = (self.path / ".git/index").read_bytes()
        activity = self.activity.read_bytes()
        self.assertIn("would reclaim (dirty, idle 7d, archive", self.just("reclaim", "--dry-run"))
        self.assertIn("1 reclaimable", self.just("status"))
        self.assertEqual(index, (self.path / ".git/index").read_bytes())
        self.assertEqual(activity, self.activity.read_bytes())
        self.assertFalse(store.exists())
        report = self.just("reclaim")
        self.assertIn("reclaimed=1", report)
        self.assertIn("archived=1", report)
        archive_id, = [p.name for p in store.iterdir()]
        for output in (report, self.just("status")):
            self.assertIn("just restore " + archive_id, output)
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.assertEqual(self.git("branch", "--show-current"), b"main\n")
        self.assertEqual((self.path / "cache").read_text(), "ignored")
        other = self.root / "p2"
        self.git("clone", "-q", self.origin, other)
        self.git("-C", other, "remote", "set-url", "origin", self.url)
        shutil.rmtree(self.path)
        self.just("restore", archive_id)
        self.path = other
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(self.git("show", ":script"), b"staged")
        self.assertEqual((other / "script").read_text(), "modified")
        self.assertTrue(os.access(other / "script", os.X_OK))
        self.assertEqual((other / "binary").read_bytes(), b"\x00\xff")
        self.assertEqual(os.readlink(other / "link"), "script")
        self.assertIn(archive_id, self.just("archived"))

    def test_dirty_trunk_exhaustion(self):
        self.git("switch", "-q", "main")
        (self.path / "draft").write_text("keep")
        self.idle(169)
        self.assertEqual(self.tool("claim.sh", self.pid).strip(), str(self.path))
        self.assertIn("archived=1", (self.runtime / "last-reclaim").read_text())
        self.assertIn("dirty, idle 7d", self.just("archived"))

    def test_dirty_guards(self):
        draft = self.path / "draft"
        draft.write_text("keep")
        self.idle(169)
        fifo = self.root / "terminal"
        os.mkfifo(fifo)
        for command in (("sleep", "60"), ("bash", "-c", f"read -r line < '{fifo}'")):
            server = self.start(*command, cwd=self.path)
            self.assertIn("in use", self.just("reclaim"))
            server.terminate()
            server.wait()
            self.idle(169)
        for name in ("ps", "lsof"):
            stub = self.root / name
            stub.write_text("#!/bin/sh\nexit 1\n")
            stub.chmod(0o755)
            self.assertIn(name + " failed", self.just("reclaim"))
            stub.unlink()
        os.mkfifo(self.path / "pipe")
        self.assertIn("unsupported", self.just("reclaim"))
        (self.path / "pipe").unlink()
        self.git("worktree", "add", "-q", "../side", "main")
        self.assertIn("linked-worktrees", self.just("reclaim"))
        self.assertEqual(draft.read_text(), "keep")
        self.assertFalse((self.runtime.parent / "archives").exists())

    def test_archive_fsync_disk_full(self):
        draft = self.path / "draft"
        draft.write_text("unsaved")
        self.idle(169)
        # Inject ENOSPC only while publishing in this disposable workspace.
        (self.root / "sitecustomize.py").write_text("""
import errno
import os
from pathlib import Path
original = os.fsync
def full(fd):
    if any(Path(".spork.local/archives").glob(".writing-*/manifest.json")):
        raise OSError(errno.ENOSPC, "archive disk full")
    original(fd)
os.fsync = full
""")
        self.env["PYTHONPATH"] = str(self.root)
        report = self.just("reclaim")
        self.assertIn("archive disk full", report)
        self.assertIn("archived=0", report)
        self.assertEqual(draft.read_text(), "unsaved")
        self.assertEqual(self.just("archived").strip(), "")

    def test_pack_failures_and_late_changes(self):
        draft = self.path / "draft"
        draft.write_text("original")
        self.git("add", "draft")
        draft.write_text("unstaged")
        self.idle(169)
        wrapper = self.root / "git"
        real = shutil.which("git")
        for command in ("printf truncated; exit 0", "printf partial; exit 1"):
            wrapper.write_text(f'#!/bin/bash\ncase " $* " in *" pack-objects "*) {command};; esac\n'
                               f'exec "{real}" "$@"\n')
            wrapper.chmod(0o755)
            self.assertIn("skipped=1", self.just("reclaim"))
            self.assertEqual(self.just("archived").strip(), "")
            self.assertEqual(draft.read_text(), "unstaged")
        self.pin.parent.mkdir()
        for command in ("printf broken > .spork.local/archives/*/objects.pack",
                        f"touch '{self.pin}'", "echo newer > p1/draft"):
            wrapper.write_text('#!/bin/bash\ncase " $* " in *" fsck "*)\n'
                               'if ! compgen -G ".spork.local/archives/.writing-*/manifest.json" >/dev/null; then\n'
                               f'{command}\nfi;; esac\nexec "{real}" "$@"\n')
            report = self.just("reclaim")
            self.assertIn("skipped=1", report)
            self.assertIn("just restore", report)
            self.assertEqual(self.git("show", ":draft"), b"original")
            self.assertEqual(self.git("branch", "--show-current"), b"topic\n")
            self.pin.unlink(missing_ok=True)
        self.assertEqual(draft.read_text(), "newer\n")

    def test_guards(self):
        self.pr()
        work = self.path / "unfinished"
        work.touch()
        self.assertIn("dirty", self.just("reclaim"))
        work.unlink()
        server = self.start("sleep", "60", cwd=self.path)
        self.assertIn("in use", self.just("reclaim"))
        server.terminate()
        server.wait()
        self.git("worktree", "add", "-q", "../side", "main")
        self.assertIn("linked-worktrees", self.just("reclaim"))
        self.assertTrue((self.root / "side/.git").is_file())
        self.assertEqual(self.git("branch", "--show-current"), b"topic\n")


if __name__ == "__main__":
    unittest.main()
