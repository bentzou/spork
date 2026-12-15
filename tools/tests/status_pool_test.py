"""Exercise the actual just recipe against a disposable workspace."""
import fcntl
import shutil
import time
import unittest

if __package__:
    from .lifecycle_test import Workspace
else:
    from lifecycle_test import Workspace


class PoolStatusTest(Workspace):
    def setUp(self):
        super().setUp()
        shutil.copy(self.tools.parent / "examples/justfile.example", self.root / "justfile")
        self.env["GIT_ALLOW_PROTOCOL"] = ""
        stub = self.root / "gh"
        stub.write_text("#!/bin/sh\ntouch network-call\nexit 1\n")
        stub.chmod(0o755)
        self.env["PATH"] = f"{self.root}:{self.env['PATH']}"

    def status(self, *args):
        worker = self.start("just", "status", *args)
        out, err = worker.communicate(timeout=30)
        self.assertEqual(worker.returncode, 0, err)
        self.assertFalse((self.root / "network-call").exists())
        return out

    def test_missing_runtime_and_read_only(self):
        self.runtime.rmdir()
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.rglob("*")
                    if p.is_file()}
        before = snapshot()
        self.assertEqual(self.status().strip(), "1 open · 0 in use · 0 parked · 0 reclaimable")
        self.assertRegex(self.status("--all"), r"p1 +open +main")
        self.assertEqual(before, snapshot())
        self.assertFalse(self.runtime.exists())
        self.git("switch", "-qc", "topic")
        self.assertIn("unknown idle age", self.status())
        self.assertFalse(self.runtime.exists())
        self.activity.parent.mkdir(parents=True)
        self.activity.write_text("{")
        (self.runtime / "last-sync").write_text("malformed")
        before = snapshot()
        self.assertIn("invalid metadata", self.status())
        self.assertEqual(before, snapshot())

    def test_worktree_group_and_pin(self):
        self.git("worktree", "add", "-q", "-b", "pr-22", "../p1-side")
        self.pin.parent.mkdir()
        self.pin.touch()
        out = self.status()
        self.assertEqual(out.splitlines()[0], "0 open · 0 in use · 1 parked · 0 reclaimable")
        pool, linked = out.split("Linked worktrees")
        self.assertIn("manual pin", pool)
        self.assertNotIn("pr-22", pool)
        self.assertIn("BRANCH (WORKTREE)", linked)
        self.assertRegex(linked, r"p1 .*#22 +pr-22 \(p1-side\)")
        self.pin.unlink()
        self.assertTrue(self.status().startswith("1 open"))
        self.git("switch", "-qc", "topic")
        self.assertIn("linked-worktrees", self.status())

    def test_sync_during_dirty_checkout_and_stale_marker(self):
        lock = self.runtime / "locks/p1"
        lock.parent.mkdir()
        (self.path / "untracked").touch()
        with lock.open("w") as worker, (self.runtime / "sync.flock").open("w") as sync:
            for stream in (worker, sync):
                fcntl.flock(stream, fcntl.LOCK_EX)
            worker.write("reclaiming")
            worker.flush()
            out = self.status()
            self.assertRegex(out, r"p1 .*syncing")
            self.assertIn("0 parked", out)
            self.assertIn("syncing in background", out)
        self.assertIn("dirty", self.status())
        self.assertIn("1 parked", self.status())

    def test_sync_finishes_inside_git_status(self):
        # Return a transient dirty observation after the worker has already exited.
        (self.path / "transient").touch()
        wrapper = self.root / "git"
        wrapper.write_text(f"""#!/bin/bash
git={shutil.which('git')}
if [[ " $* " == *" status "* && -f p1/transient ]]; then
    . .spork/tools/_lib.sh
    begin_clone p1 syncing || exit 1
    "$git" "$@"
    mv p1/transient finished
    exit 0
fi
exec "$git" "$@"
""")
        wrapper.chmod(0o755)
        out = self.status()
        self.assertTrue((self.root / "finished").exists())
        self.assertIn("0 parked", out)
        self.assertRegex(out, r"p1 .*syncing .*main")
        self.assertTrue(self.status().startswith("1 open"))

    def test_legacy_sync_and_latest_pass(self):
        (self.runtime / "last-sync").write_text(
            f"{int(time.time())} 6 pulled=p2 fetched=p3,p4 failed=p5\n")
        (self.runtime / "last-reclaim").write_text(
            "reclaim: reclaimed=1 refreshed=0 skipped=1\np2: reclaimed (idle 7d)\np3: skipped (dirty)\n")
        out = self.status()
        self.assertIn("pulled p2 · fetched 2 · 1 failed (p5)", out)
        self.assertIn("reclaimed=1 refreshed=0 skipped=1", out)
        self.assertIn("p2: reclaimed", out)
        self.assertNotIn("p3: skipped", out)

    def test_same_summary_in_both_readouts(self):
        sync = self.runtime / "last-sync"
        latest = self.runtime / "last-reclaim"
        for suffix, archived in [("", ""), (" archived=0", " · 0 archived"),
                                 (" archived=2", " · 2 archived")]:
            with self.subTest(suffix=suffix):
                summary = f"reclaimed=3 refreshed=12 skipped=1{suffix}"
                sync.write_text(f"{int(time.time())} 6 pulled= fetched= failed= {summary}\n")
                latest.write_text(f"reclaim: {summary}\np1: refreshed (idle)\np2: skipped (dirty)\n")
                before = [(p.stat().st_mtime_ns, p.read_bytes()) for p in (sync, latest)]
                out = self.status()
                self.assertTrue(out.endswith(
                    f"(6s): 12 updated · 3 reclaimed{archived}\n"
                    f"Last reclaim: {summary}\np1: refreshed (idle)\n"), out)
                self.assertEqual(before, [(p.stat().st_mtime_ns, p.read_bytes()) for p in (sync, latest)])

    def test_newer_manual_pass_keeps_restore_for_skipped_cleanup(self):
        (self.runtime / "last-sync").write_text(
            f"{int(time.time())} 6 pulled= fetched=p1 failed= "
            "reclaimed=1 refreshed=2 skipped=0 archived=0\n")
        summary = "reclaimed=1 refreshed=0 skipped=2 archived=2"
        saved = ("p1: reclaimed (idle, archive a1, just restore a1)\n"
                 "p2: skipped (changed, archive a2, just restore a2)\n")
        (self.runtime / "last-reclaim").write_text(
            f"reclaim: {summary}\n{saved}p3: skipped (dirty)\n")
        out = self.status()
        self.assertTrue(out.endswith(
            "(6s): 2 updated · 1 reclaimed · 0 archived · fetched 1\n"
            f"Last reclaim: {summary}\n{saved}"), out)

    def test_invalid_summary_hides_details_and_preserves_sync_metadata(self):
        for summary in ("reclaimed=1 refreshed=2", "reclaimed=1 refreshed=2 skipped=-1",
                        "reclaimed=1 refreshed=2 skipped=0 archived=1 extra"):
            with self.subTest(summary=summary):
                (self.runtime / "last-sync").write_text(
                    f"{int(time.time())} 6 pulled=p1 fetched= failed= {summary}\n")
                (self.runtime / "last-reclaim").write_text(
                    f"reclaim: {summary}\np1: reclaimed (idle, just restore a1)\n")
                out = self.status()
                self.assertTrue(out.endswith("(6s): pulled p1\n"), out)


if __name__ == "__main__":
    unittest.main()
