"""Exercise background sync with a local origin and diverged clones."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class SyncTrunkTest(unittest.TestCase):
    def test_only_fast_forward_clean_unoccupied_trunk(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "user.name=Test", "-c", "user.email=t@example.com", *map(str, args)],
                    stderr=subprocess.DEVNULL, text=True).strip()
            origin = root / "origin.git"
            git("init", "--bare", origin)
            git("--git-dir", origin, "symbolic-ref", "HEAD", "refs/heads/main")
            seed = root / "seed"
            git("clone", origin, seed)
            git("-C", seed, "commit", "--allow-empty", "-m", "base")
            git("-C", seed, "push", "origin", "main")
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / ".spork").symlink_to(Path(__file__).resolve().parents[2])
            local = workspace / ".spork.local"
            runtime = local / "runtime"
            runtime.mkdir(parents=True)
            (local / "config").write_text(f"ORIGIN_URL={origin}\nTRUNK_BRANCH=main\n")
            mirror = runtime / "mirror.git"
            git("clone", "--mirror", origin, mirror)
            tips = {}
            for name in ("p1", "p2", "p3", "p4", "p5", "p6", "p7"):
                clone = workspace / name
                git("clone", origin, clone)
                git("-C", clone, "remote", "add", "mirror", mirror)
                git("-C", clone, "config", "remote.mirror.fetch", "+refs/heads/*:refs/remotes/origin/*")
                if name == "p7":
                    git("-C", clone, "commit", "--allow-empty", "-m", "local work")
                tips[name] = git("-C", clone, "rev-parse", "HEAD")
            # Simulate a manual pin after eligibility but before refresh.
            pins = runtime / "pins"
            pins.mkdir()
            hooks = workspace / "p6/.git/hooks"
            hooks.mkdir(exist_ok=True)
            git("-C", workspace / "p6", "config", "core.hooksPath", hooks)
            hook = hooks / "reference-transaction"
            hook.write_text(f"#!/bin/sh\ntouch '{pins}/p6'\n")
            hook.chmod(0o755)
            (workspace / "p2/work.txt").write_text("keep")
            git("-C", workspace / "p3", "checkout", "-b", "feature")
            claim = runtime / "claims/p4"
            claim.mkdir(parents=True)
            (claim / "pid").write_text(str(os.getpid()))
            git("-C", seed, "commit", "--allow-empty", "-m", "remote work")
            git("-C", seed, "push", "origin", "main")
            target = git("-C", seed, "rev-parse", "HEAD")
            env = {**os.environ, "SPORK_PROC_SWEEP_LOADED": "1",
                   "CODEX_SESSIONS_DIR": str(root / "codex"),
                   "CLAUDE_PROJECTS_DIR": str(root / "claude"),
                   "SPORK_PROC_SWEEP": f"bash\t{workspace}/p5"}
            subprocess.run(["bash", str(workspace / ".spork/tools/sync-bg.sh")],
                           cwd=workspace, env=env, check=True)
            self.assertEqual(git("-C", workspace / "p1", "rev-parse", "HEAD"), target)
            log = (runtime / "sync.log").read_text()
            self.assertIn("refreshed=1", log)
            (runtime / "last-reclaim").unlink()
            status = subprocess.check_output(["bash", str(workspace / ".spork/tools/status-all.sh")],
                                             cwd=workspace, env=env, text=True)
            self.assertIn("1 updated · 0 reclaimed", status)
            self.assertIn("unpushed or diverged trunk", log)
            self.assertTrue((pins / "p6").exists())
            activity = runtime / "activity/p1"
            record = json.loads(activity.read_text())
            self.assertEqual(record["workspace"], 0)
            self.assertEqual(record["state"][1], target)
            for name in ("p2", "p3", "p4", "p5", "p6", "p7"):
                self.assertEqual(git("-C", workspace / name, "rev-parse", "HEAD"), tips[name])
            self.assertEqual((workspace / "p2/work.txt").read_text(), "keep")
            git("-C", workspace / "p1", "commit", "--allow-empty", "-m", "new local work")
            local_tip = git("-C", workspace / "p1", "rev-parse", "HEAD")
            origin.rename(root / "unavailable.git")
            subprocess.run(["bash", str(workspace / ".spork/tools/sync-bg.sh")],
                           cwd=workspace, env=env, check=True)
            self.assertEqual(git("-C", workspace / "p1", "rev-parse", "HEAD"), local_tip)
            self.assertIn("failed=mirror", (runtime / "last-sync").read_text())


if __name__ == "__main__":
    unittest.main()
