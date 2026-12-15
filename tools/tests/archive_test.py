"""Archive recipes in a disposable pool, including a source with no remote."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        repo = Path(__file__).resolve().parents[2]
        (self.root / ".spork").symlink_to(repo)
        shutil.copy(repo / "examples/justfile.example", self.root / "justfile")
        local = self.root / ".spork.local"
        local.mkdir()
        self.store = local / "archives"
        (local / "config").write_text("ORIGIN_URL=fixture\nTRUNK_BRANCH=main\n")
        self.env = dict(os.environ, HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1",
                        CODEX_SESSIONS_DIR=str(self.root / "logs"),
                        CLAUDE_PROJECTS_DIR=str(self.root / "claude"), PYTHONDONTWRITEBYTECODE="1")
        self.src = self.root / "p5"
        self.dst = self.root / "p1"
        self.src.mkdir()
        self.git("init", "-qb", "main")
        self.git("remote", "add", "origin", "fixture")
        (self.src / "file").write_text("base")
        (self.src / ".gitignore").write_text("cache\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        shutil.copytree(self.src, self.dst)
        self.git("checkout", "-qb", "feature/one")
        (self.src / "local").write_text("local only")
        self.git("add", ".")
        self.git("commit", "-qm", "never pushed")
        (self.src / "file").write_text("staged")
        self.git("add", "file")
        (self.src / "file").write_text("unstaged")
        (self.src / "local").unlink()
        (self.src / "run me").write_bytes(b"\x00\xff")
        (self.src / "run me").chmod(0o755)
        (self.src / "link").symlink_to("file")

    def git(self, *args, path=None):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c",
                                        "user.email=t@test", *args], cwd=path or self.src,
                                       env=self.env)

    def just(self, *args, ok=True):
        result = subprocess.run(["just", *args], cwd=self.root, env=self.env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode == 0, ok, (result.stdout, result.stderr))
        return result.stdout.strip()

    def test_round_trip_without_source_and_repeated_snapshots(self):
        logs = self.root / "logs/2026/01/02"
        logs.mkdir(parents=True)
        (logs / "rollout-test.jsonl").write_text(
            '{"type":"session_meta","payload":{"id":"test-id","cwd":"' + str(self.src) +
            '","title":"Example title"}}\n')
        (self.src / "cache").write_text("ignored")
        first = self.just("archive", "p5", "idle work")
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o700)
        listing = self.just("archived")
        for value in (first, "idle work", "feature/one", "test-id", "Example title"):
            self.assertIn(value, listing)
        head = self.git("rev-parse", "HEAD")
        status = self.git("status", "--porcelain")
        (self.src / "file").write_text("latest")
        second = self.just("archive", "p5")
        self.assertNotEqual(first, second)
        shutil.rmtree(self.src)
        other = self.root / "p2"
        shutil.copytree(self.dst, other)
        self.just("restore", "p5")
        self.assertEqual((self.dst / "file").read_text(), "latest")
        self.just("restore", first)
        self.assertEqual(self.git("rev-parse", "HEAD", path=other), head)
        self.assertEqual(self.git("branch", "--show-current", path=other), b"feature/one\n")
        self.assertEqual(self.git("status", "--porcelain", path=other), status)
        self.assertEqual(self.git("show", ":file", path=other), b"staged")
        self.assertEqual((other / "file").read_text(), "unstaged")
        self.assertFalse((other / "cache").exists())
        self.assertEqual((other / "run me").read_bytes(), b"\x00\xff")
        self.assertTrue(os.access(other / "run me", os.X_OK))
        self.assertEqual(os.readlink(other / "link"), "file")
        self.assertEqual(set(p.name for p in self.store.iterdir()), {first, second})

    def test_reclaim_api_rechecks_under_the_same_lock(self):
        result = subprocess.run(["bash", "-ec", """
            . .spork/tools/_lib.sh
            . .spork/tools/archive.sh
            begin_clone p5 archiving
            id=$(archive_locked p5 inactivity)
            archive_matches_locked p5 "$id"
            echo newer > p5/file
            if archive_matches_locked p5 "$id"; then exit 1; fi
        """], cwd=self.root, env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("source differs", result.stderr)
        self.assertIn("inactivity", self.just("archived"))

    def test_failed_checkout_holds_then_releases_claim_and_retains_archive(self):
        archive = self.just("archive", "p5")
        wrapper = self.root / "git"
        wrapper.write_text('#!/bin/bash\ncase " $* " in *" read-tree -m -u "*) '
                           'test -s .spork.local/runtime/claims/p1/pid && touch held; exit 1;; esac\n'
                           f'exec "{shutil.which("git")}" "$@"\n')
        wrapper.chmod(0o755)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        self.just("restore", archive, ok=False)
        self.assertTrue((self.root / "held").exists())
        self.assertFalse((self.root / ".spork.local/runtime/claims/p1").exists())
        self.assertIn(archive, self.just("archived"))
        wrapper.unlink()
        self.just("restore", archive)
        self.assertEqual((self.dst / "file").read_text(), "unstaged")

    def test_truncated_pack_never_published(self):
        wrapper = self.root / "git"
        wrapper.write_text('#!/bin/bash\ncase " $* " in *" pack-objects "*) '
                           'printf partial; exit 0;; esac\n'
                           f'exec "{shutil.which("git")}" "$@"\n')
        wrapper.chmod(0o755)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        self.just("archive", "p5", ok=False)
        self.assertEqual(list(self.store.iterdir()), [])
        self.assertEqual(self.git("show", ":file"), b"staged")
        self.assertEqual((self.src / "file").read_text(), "unstaged")

    def test_incomplete_and_corrupt(self):
        folder = self.store / self.just("archive", "p5")
        shutil.copytree(folder, self.store / ".writing-partial")
        (folder / "objects.pack").write_bytes(b"broken")
        self.just("restore", "p5", ok=False)
        self.assertEqual((self.dst / "file").read_text(), "base")
        self.assertTrue(folder.exists())
        (folder / "manifest.json").write_text("{}")
        self.assertEqual(self.just("archived"), "")
        self.just("restore", folder.name, ok=False)

    def test_busy_target_and_collisions(self):
        (self.src / "cache").write_text("tracked")
        self.git("add", "-f", "cache")
        archive = self.just("archive", "p5")
        self.git("branch", "feature/one", path=self.dst)
        before = self.git("rev-parse", "feature/one", path=self.dst)
        (self.dst / "cache").write_text("keep")
        self.just("restore", archive, ok=False)
        self.assertEqual((self.dst / "cache").read_text(), "keep")
        (self.dst / "cache").unlink()
        self.just("claim", str(os.getpid()))
        self.just("restore", archive, ok=False)
        self.just("release", "p1", str(os.getpid()))
        self.just("restore", archive)
        self.assertEqual(self.git("rev-parse", "feature/one", path=self.dst), before)
        self.assertTrue(self.git("branch", "--show-current", path=self.dst).startswith(b"spork-restore-"))

    def test_unsupported_source(self):
        os.mkfifo(self.src / "pipe")
        self.just("archive", "p5", ok=False)
        (self.src / "pipe").unlink()
        self.git("add", "-N", "run me")
        self.just("archive", "p5", ok=False)
        self.git("reset", "-q", "--", "run me")
        self.git("worktree", "add", "-qb", "linked", "../side")
        self.just("archive", "p5", ok=False)
        self.just("archive", "side", ok=False)
        self.assertEqual(self.just("archived"), "")


if __name__ == "__main__":
    unittest.main()
