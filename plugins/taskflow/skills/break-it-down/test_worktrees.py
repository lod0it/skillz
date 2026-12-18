"""Tests for worktrees.py: python3 -m unittest test_worktrees (from this folder)."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import tasks  # noqa: E402
from test_tasks import TASKS_MD, task_text  # noqa: E402


class WorktreeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        self.remote, self.main, self.other = base / "remote.git", base / "main", base / "other"
        self.git(base, "init", "--bare", "-b", "main", str(self.remote))
        self.git(base, "clone", str(self.remote), str(self.main))
        self.git(self.main, "checkout", "-b", "main")
        (self.main / "TASKS.md").write_text(TASKS_MD, encoding="utf-8")
        (self.main / ".gitignore").write_text(".claude/worktrees/\n", encoding="utf-8")
        self.tool(self.main, "init")
        for i in range(10, 14):
            (self.main / "tasks/03_ready" / f"{i}_x.md").write_text(task_text(str(i), title=f"T{i}"), encoding="utf-8")
        (self.main / "code.txt").write_text("a\n", encoding="utf-8")
        self.tool(self.main, "index")
        self.commit(self.main, "start")
        self.git(self.main, "push", "-u", "origin", "main")
        self.git(base, "clone", str(self.remote), str(self.other))

    def git(self, cwd, *args):
        done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def tool(self, cwd, *args):
        done = subprocess.run([sys.executable, str(HERE / "tasks.py"), *args], cwd=cwd, env=self.env,
                              capture_output=True, text=True)
        return done.returncode, done.stdout + done.stderr

    def commit(self, cwd, text):
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-m", text)

    def tree(self, name="grill"):
        path = self.main / ".claude/worktrees" / name
        self.git(self.main, "worktree", "add", "-b", name, str(path))
        return path

    def write(self, cwd, name, text):
        (cwd / name).write_text(text, encoding="utf-8")
        self.commit(cwd, name)

    def head(self, cwd, ref="HEAD"):
        return self.git(cwd, "rev-parse", ref)

    def test_land_pushes_updates_main_and_removes_the_worktree(self):
        wt = self.tree()
        self.write(wt, "adr.md", "x")
        sha = self.head(wt)
        code, out = self.tool(wt, "land")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(self.remote, "main"), sha)
        self.assertEqual(self.head(self.main), sha)
        self.assertFalse(wt.exists())
        self.assertEqual(self.git(self.main, "branch", "--list", "grill"), "")

    def test_land_settles_a_conflict_in_the_generated_index(self):
        wt = self.tree()
        self.tool(wt, "move", "10", "done")
        self.commit(wt, "ten")
        self.tool(self.other, "move", "11", "done")
        self.commit(self.other, "eleven")
        self.git(self.other, "push")
        code, out = self.tool(wt, "land")
        self.assertEqual(code, 0, out)
        for i in (10, 11):
            self.assertTrue((self.main / "tasks/99_done" / f"{i}_x.md").exists())
        self.assertEqual(self.tool(self.main, "check")[0], 0)
        self.assertEqual(self.git(self.main, "status", "--porcelain"), "")

    def test_land_aborts_on_a_real_conflict_and_keeps_everything(self):
        wt = self.tree()
        self.write(wt, "code.txt", "mine\n")
        self.write(self.other, "code.txt", "theirs\n")
        self.git(self.other, "push")
        sha, remote = self.head(wt), self.head(self.remote, "main")
        code, out = self.tool(wt, "land")
        self.assertEqual(code, 1)
        self.assertIn("code.txt", out)
        self.assertEqual((self.head(wt), self.head(self.remote, "main")), (sha, remote))
        self.assertEqual(self.git(wt, "status", "--porcelain"), "")

    def test_land_keeps_a_hand_edit_of_tasks_md_on_both_sides(self):
        wt = self.tree()
        for cwd, word in ((wt, "mine"), (self.other, "theirs")):
            f = cwd / "TASKS.md"
            f.write_text(f.read_text(encoding="utf-8").replace("Text after the index.", word), encoding="utf-8")
            self.commit(cwd, word)
        self.git(self.other, "push")
        code, out = self.tool(wt, "land")
        self.assertEqual(code, 1)
        self.assertIn("TASKS.md", out)

    def test_land_refuses_uncommitted_files_and_the_main_checkout(self):
        wt = self.tree()
        (wt / "new.txt").write_text("x", encoding="utf-8")
        self.assertIn("commit first", self.tool(wt, "land")[1])
        self.assertTrue(wt.exists())
        self.assertIn("main checkout", self.tool(self.main, "land")[1])

    def test_land_never_pushes_the_local_commits_of_main(self):
        wt = self.tree()
        self.write(self.main, "unverified.txt", "x")
        self.write(wt, "adr.md", "x")
        code, out = self.tool(wt, "land")
        self.assertEqual(code, 0, out)
        self.assertIn("run the suite before you push", out)
        self.assertNotIn("unverified.txt", self.git(self.remote, "ls-tree", "--name-only", "main"))
        self.assertTrue((self.main / "adr.md").exists() and (self.main / "unverified.txt").exists())

    def test_work_in_progress_in_main_survives(self):
        wt = self.tree()
        (self.main / "code.txt").write_text("work in progress\n", encoding="utf-8")
        self.write(wt, "code.txt", "landed\n")
        code, out = self.tool(wt, "land")
        self.assertEqual(code, 0, out)
        self.assertIn("NOT updated", out)
        self.assertEqual((self.main / "code.txt").read_text(encoding="utf-8"), "work in progress\n")

    def test_a_running_suite_defers_the_update_of_main(self):
        wt = self.tree()
        self.write(wt, "adr.md", "x")
        before = self.head(self.main)
        lock = tasks.lock_path(self.main)
        self.assertTrue(tasks.acquire_lock(lock, "suite", 0))
        code, out = self.tool(wt, "land", "--wait", "0")
        self.assertIn("a suite is running", out)
        self.assertEqual((code, self.head(self.main)), (0, before))
        self.assertTrue(lock.exists())
        lock.unlink()
        self.tool(self.main, "sync")
        self.assertEqual(self.head(self.main), self.head(self.remote, "main"))

    def test_sync_removes_only_landed_idle_clean_worktrees(self):
        names = ("landed", "fresh", "open", "dirty", "locked")
        trees = {n: self.tree(n) for n in names}
        for n in ("landed", "dirty", "locked"):
            self.write(trees[n], f"{n}.txt", "x")
            self.assertEqual(self.tool(trees[n], "land", "--keep")[0], 0)
        self.write(trees["open"], "open.txt", "x")
        (trees["dirty"] / "left.txt").write_text("x", encoding="utf-8")
        self.git(self.main, "worktree", "lock", str(trees["locked"]))
        self.tool(self.main, "sync")
        self.assertTrue(all(t.exists() for t in trees.values()), "nothing is idle yet")
        code, out = self.tool(self.main, "sync", "--idle", "0")
        self.assertEqual(code, 0, out)
        self.assertEqual({n for n in names if trees[n].exists()}, {"fresh", "open", "dirty", "locked"})


if __name__ == "__main__":
    unittest.main()
