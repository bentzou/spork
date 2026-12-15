"""Lifecycle races in a disposable Spork workspace with no network remotes."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.tools = self.root / ".spork/tools"
        self.tools.parent.symlink_to(Path(__file__).resolve().parents[2])
        self.runtime = self.root / ".spork.local/runtime"
        self.runtime.mkdir(parents=True)
        (self.runtime.parent / "config").write_text("ORIGIN_URL=fixture\nTRUNK_BRANCH=main\n")
        self.path = self.root / "p1"
        self.path.mkdir()
        self.env = dict(os.environ, SPORK_PROC_SWEEP_LOADED="1", SPORK_PROC_SWEEP="",
                        CLAUDE_PROJECTS_DIR=str(self.root / "claude"),
                        CODEX_SESSIONS_DIR=str(self.root / "codex"))
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", "fixture")
        self.git("commit", "-qm", "base", "--allow-empty")
        self.pid = str(os.getpid())
        self.activity = self.runtime / "activity/p1"
        self.claim = self.runtime / "claims/p1"
        self.pin = self.runtime / "pins/p1"

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.email=test@example.org",
                                        "-c", "user.name=Test", *args], cwd=self.path)

    def start(self, *args, cwd=None):
        child = subprocess.Popen(args, cwd=cwd or self.root, env=self.env, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def finish():
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)
        self.addCleanup(finish)
        return child

    def tool(self, script, *args, ok=True):
        process = self.start("bash", self.tools / script, *args)
        out, err = process.communicate(timeout=30)
        self.assertEqual(process.returncode == 0, ok, (script, out, err))
        return out

    def observe(self):
        worker = self.start("bash", "-c", """
            . .spork/tools/_lib.sh
            begin_clone p1 syncing && lifecycle fetch p1 "$CLONE_KEY"
        """)
        out, err = worker.communicate(timeout=30)
        self.assertEqual(worker.returncode, 0, (out, err))


class LifecycleTest(Workspace):
    def test_stale_claim_has_one_winner_and_late_release_is_safe(self):
        self.claim.mkdir(parents=True)
        (self.claim / "pid").write_text("999999")
        owners = [self.start("sleep", "90") for _ in range(4)]
        workers = [self.start("bash", self.tools / "claim-one.sh", "p1", str(owner.pid))
                   for owner in owners]
        winners = [str(owner.pid) for worker, owner in zip(workers, owners)
                   if worker.communicate(timeout=30)[0].strip() == str(self.path)]
        self.assertEqual(len(winners), 1)
        self.tool("release.sh", "p1", self.pid, ok=False)
        self.assertEqual((self.claim / "pid").read_text().strip(), winners[0])
        self.tool("release.sh", "p1", winners[0])
        self.assertGreater(json.loads(self.activity.read_text())["session"], 0)

    def test_killed_worker_releases_lock_and_status_ignores_stale_label(self):
        worker = self.start("bash", "-c", """
            . .spork/tools/_lib.sh
            begin_clone p1 syncing || exit 1
            echo locked
            exec sleep 90
        """)
        self.assertEqual(worker.stdout.readline().strip(), "locked")
        self.assertIn("syncing", self.tool("status-all.sh"))
        self.tool("claim.sh", self.pid, ok=False)
        self.tool("claim-one.sh", "p1", self.pid, ok=False)
        self.tool("clean.sh", "p1", "--force", ok=False)
        worker.kill()
        worker.wait()
        self.assertIn("open", self.tool("status-all.sh"))
        self.tool("claim.sh", self.pid)

    def test_pinned_and_ambiguous_clones_are_protected(self):
        self.pin.parent.mkdir()
        self.pin.touch()
        self.assertIn("pinned", self.tool("status-all.sh"))
        self.tool("claim-one.sh", "p1", self.pid, ok=False)
        self.tool("clean.sh", "p1", "--force", ok=False)
        self.pin.unlink()
        self.claim.mkdir(parents=True)
        self.tool("claim.sh", self.pid, ok=False)
        self.claim.rmdir()
        self.git("worktree", "add", "-q", "-b", "feature", "../side")
        self.assertEqual(json.loads(self.tool("policy.sh", "p1", "0"))["reason"],
                         "linked-worktrees")
        self.tool("claim-one.sh", "side", self.pid, ok=False)
        self.tool("clean.sh", "side", "--force", ok=False)
        (self.root / "alias").symlink_to(self.path)
        self.tool("claim-one.sh", "alias", self.pid, ok=False)

    def test_fresh_process_check_and_probe_failure(self):
        server = self.start("sleep", "90", cwd=self.path)
        self.tool("claim-one.sh", "p1", self.pid, ok=False)
        server.kill()
        server.wait()
        (self.path / "work").touch()
        self.env["PATH"] = str(self.root) + ":" + self.env["PATH"]
        for tool in ("ps", "lsof"):
            stub = self.root / tool
            stub.write_text("#!/bin/sh\nexit 2\n")
            stub.chmod(0o755)
            self.tool("clean.sh", "p1", "--force", ok=False)
            self.tool("claim-one.sh", "p1", self.pid, ok=False)
            self.assertTrue((self.path / "work").exists())
            stub.unlink()

    def test_identity_and_pin_rechecked_inside_worker(self):
        for change in ("mv p1 old && git clone -q old p1 && git -C p1 remote set-url origin fixture",
                       "mkdir -p .spork.local/runtime/pins && touch .spork.local/runtime/pins/p1"):
            worker = self.start("bash", "-c", f"""
                . .spork/tools/_lib.sh
                begin_clone p1 syncing || exit 2
                {change} || exit 2
                lifecycle fetch p1 "$CLONE_KEY"
            """)
            self.assertEqual(worker.wait(timeout=20), 1)

    def test_foreground_fetch_and_fast_forward_respect_pin_and_activity(self):
        # Use a local bare remote outside the working tree.
        origin = self.root / ".origin.git"
        self.git("clone", "--bare", ".", origin)
        self.git("remote", "set-url", "origin", origin)
        (self.runtime.parent / "config").write_text(f"ORIGIN_URL='{origin}'\nTRUNK_BRANCH=main\n")
        self.git("fetch", "-q", "origin")
        self.git("branch", "--set-upstream-to=origin/main")
        self.git("commit", "-qm", "remote", "--allow-empty")
        remote = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", "HEAD^")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.pin.parent.mkdir()
        self.pin.touch()
        self.assertIn("skipped", self.tool("pull-all.sh", "--fetch-only"))
        self.assertNotEqual(remote, self.git("rev-parse", "origin/main"))
        self.pin.unlink()
        self.assertIn("updated", self.tool("pull-all.sh"))
        self.assertEqual(remote, self.git("rev-parse", "HEAD"))
        self.assertEqual(json.loads(self.activity.read_text())["workspace"], 0)

    def test_locked_reclaim_plan_matches_dry_run(self):
        self.observe()
        plan = json.loads(self.tool("policy.sh", "p1", "0"))
        self.assertEqual(plan["reason"], "snapshot-required")
        worker = self.start("bash", "-c", """
            . .spork/tools/_lib.sh
            begin_clone p1 reclaiming || exit 1
            lifecycle reclaim-plan p1 "$CLONE_KEY" 0 0
        """)
        out, err = worker.communicate(timeout=30)
        self.assertEqual(worker.returncode, 0, err)
        self.assertEqual(plan["state"], json.loads(out)["state"])

    def test_post_checkout_pin_stops_even_forced_clean(self):
        hook = self.path / ".git/hooks/post-checkout"
        hook.parent.mkdir(exist_ok=True)
        self.git("config", "core.hooksPath", str(hook.parent))
        self.pin.parent.mkdir()
        hook.write_text(f"#!/bin/sh\ntouch '{self.pin}'\n")
        hook.chmod(0o755)
        work = self.path / "work"
        work.touch()
        self.tool("clean.sh", "p1", "--force", ok=False)
        self.assertTrue(self.pin.exists())
        self.assertTrue(work.exists())

    def test_activity_baseline_repeated_edits_and_dry_run(self):
        preview = json.loads(self.tool("policy.sh", "p1", "0"))
        self.assertEqual(preview["reason"], "unknown-age")
        self.assertFalse(self.activity.exists())
        self.observe()
        data = json.loads(self.activity.read_text())
        self.assertGreaterEqual(data["baseline"], int(time.time()) - 20)
        self.assertEqual(data["workspace"], 0)
        work = self.path / "work"
        work.write_text("one")
        self.observe()
        data = json.loads(self.activity.read_text())
        self.assertGreater(data["workspace"], 0)
        data["workspace"] = 1
        self.activity.write_text(json.dumps(data))
        work.write_text("two")
        plan = json.loads(self.tool("policy.sh", "p1", "3600"))
        self.assertEqual(plan["reason"], "recent")
        self.assertEqual(json.loads(self.activity.read_text()), data)
        self.observe()
        self.assertGreater(json.loads(self.activity.read_text())["workspace"], 1)
        self.activity.write_text("{")
        self.tool("policy.sh", "p1", "0", ok=False)
        self.tool("clean.sh", "p1", "--force", ok=False)
        self.assertTrue(work.exists())
