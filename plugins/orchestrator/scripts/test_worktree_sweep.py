"""Tests for worktree_sweep.py. Run with `python3 -m unittest` in this folder.

They build temp git repos with a bare remote and put a fake `gh` on PATH. The
fake answers `gh pr list --head BRANCH` from a JSON file.
"""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import worktree_sweep  # noqa: E402

FAKE_GH = """#!{python}
import json, os, sys
args = sys.argv[1:]
data = json.load(open(os.path.join(os.environ["FAKE_GH_DIR"], "prs.json")))
if args[:2] == ["pr", "list"]:
    branch = args[args.index("--head") + 1]
    if branch == "gh-fails":
        sys.exit(1)
    print(json.dumps(data.get(branch, [])))
    sys.exit(0)
sys.exit(1)
"""


def git(cwd, *args):
    subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True)


def head_of(cwd):
    return subprocess.run(["git", "-C", cwd, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        gh = os.path.join(self.bin, "gh")
        with open(gh, "w") as f:
            f.write(FAKE_GH.format(python=sys.executable))
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IXUSR)
        self.prs = {}
        remote = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
        self.main = os.path.join(self.tmp, "repo")
        subprocess.run(["git", "init", "-q", "-b", "main", self.main], check=True)
        git(self.main, "config", "user.email", "t@example.com")
        git(self.main, "config", "user.name", "T")
        git(self.main, "remote", "add", "origin", remote)
        self.commit(self.main, "base.txt")
        git(self.main, "push", "-q", "origin", "main")
        git(self.main, "remote", "set-head", "origin", "main")
        env = {"PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE_GH_DIR": self.tmp}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def commit(self, cwd, name):
        with open(os.path.join(cwd, name), "w") as f:
            f.write(name)
        git(cwd, "add", name)
        git(cwd, "commit", "-q", "-m", name)

    def set_prs(self):
        with open(os.path.join(self.tmp, "prs.json"), "w") as f:
            json.dump(self.prs, f)

    def worktree(self, name, state="MERGED", push=True, number=1):
        """A worktree under .claude/worktrees with a worktree-agent-* branch."""
        branch = f"worktree-{name}"
        path = os.path.join(self.main, ".claude", "worktrees", name)
        git(self.main, "worktree", "add", "-q", "-b", branch, path)
        self.commit(path, f"{name}.txt")
        if push:
            git(path, "push", "-q", "origin", branch)
        if state:
            self.prs[branch] = [{"number": number, "state": state, "headRefOid": head_of(path)}]
        self.set_prs()
        return path, branch

    def sweep(self, *args):
        self.set_prs()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = worktree_sweep.main_cli(["--repo", self.main, "--no-fetch", *args])
        self.assertEqual(code, 0)
        return out.getvalue()

    def branches(self):
        return subprocess.run(["git", "-C", self.main, "branch", "--format=%(refname:short)"],
                              capture_output=True, text=True).stdout.split()

    def test_dry_run_changes_nothing(self):
        path, _ = self.worktree("agent-a1")
        out = self.sweep()
        self.assertIn("REMOVE ", out)
        self.assertIn("1 removable", out)
        self.assertTrue(os.path.isdir(path))

    def test_merged_and_clean_is_removed(self):
        path, branch = self.worktree("agent-a1")
        out = self.sweep("--apply")
        self.assertIn("REMOVED", out)
        self.assertFalse(os.path.exists(path))
        self.assertNotIn(branch, self.branches())

    def test_closed_pr_and_locked_tree_removed(self):
        path, _ = self.worktree("agent-a2", state="CLOSED")
        git(self.main, "worktree", "lock", path)
        self.sweep("--apply")
        self.assertFalse(os.path.exists(path))

    def test_squash_merged_branch_deleted_when_remote_branch_gone(self):
        path, branch = self.worktree("agent-a3")
        git(self.main, "push", "-q", "origin", "--delete", branch)
        git(self.main, "fetch", "-q", "--prune", "origin")
        self.sweep("--apply")
        self.assertFalse(os.path.exists(path))
        self.assertNotIn(branch, self.branches())

    def test_open_pr_kept(self):
        path, _ = self.worktree("agent-a4", state="OPEN")
        out = self.sweep("--apply")
        self.assertIn("is open", out)
        self.assertTrue(os.path.isdir(path))

    def test_no_pr_kept(self):
        path, _ = self.worktree("agent-a5", state=None)
        out = self.sweep("--apply")
        self.assertIn("no PR for the branch", out)
        self.assertTrue(os.path.isdir(path))

    def test_gh_failure_kept(self):
        path = os.path.join(self.main, ".claude", "worktrees", "agent-a6")
        git(self.main, "worktree", "add", "-q", "-b", "gh-fails", path)
        out = self.sweep("--apply")
        self.assertIn("gh failed", out)
        self.assertTrue(os.path.isdir(path))

    def test_dirty_kept(self):
        path, _ = self.worktree("agent-a7")
        with open(os.path.join(path, "scratch.txt"), "w") as f:
            f.write("x")
        out = self.sweep("--apply")
        self.assertIn("uncommitted or untracked", out)
        self.assertTrue(os.path.isdir(path))

    def test_unpushed_kept(self):
        path, branch = self.worktree("agent-a8")
        self.commit(path, "late.txt")  # a commit after the PR head and the push
        out = self.sweep("--apply")
        self.assertIn("commits missing from the remote", out)
        self.assertTrue(os.path.isdir(path))
        self.assertIn(branch, self.branches())

    def test_never_pushed_kept(self):
        path, _ = self.worktree("agent-a9", push=False)
        self.prs[f"worktree-agent-a9"] = [{"number": 9, "state": "MERGED", "headRefOid": "0" * 40}]
        out = self.sweep("--apply")
        self.assertIn("commits missing from the remote", out)
        self.assertTrue(os.path.isdir(path))

    @unittest.skipUnless(shutil.which("lsof"), "needs lsof")
    def test_busy_kept(self):
        path, _ = self.worktree("agent-b1")
        proc = subprocess.Popen(["sleep", "30"], cwd=path)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        time.sleep(0.3)
        out = self.sweep("--apply")
        self.assertIn("working directory inside", out)
        self.assertTrue(os.path.isdir(path))

    def test_busy_check_unavailable_keeps(self):
        path, _ = self.worktree("agent-b2")
        with mock.patch.object(worktree_sweep, "busy_dirs", return_value=None):
            out = self.sweep("--apply")
        self.assertIn("lsof failed", out)
        self.assertTrue(os.path.isdir(path))

    def test_orphan_listed_and_removed_only_with_flag(self):
        orphan = os.path.join(self.main, ".claude", "worktrees", "agent-gone")
        os.makedirs(orphan)
        out = self.sweep("--apply")
        self.assertIn("ORPHAN", out)
        self.assertTrue(os.path.isdir(orphan))
        self.sweep("--apply", "--orphans")
        self.assertFalse(os.path.exists(orphan))

    def test_orphans_flag_needs_apply(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            worktree_sweep.main_cli(["--repo", self.main, "--orphans"])

    def test_idle_rule_keeps_branch(self):
        path, branch = self.worktree("agent-c1", state="OPEN")
        out = self.sweep("--apply", "--idle", "7")
        self.assertTrue(os.path.isdir(path), out)  # touched just now
        old = time.time() - 30 * 86400
        gd = subprocess.run(["git", "-C", path, "rev-parse", "--absolute-git-dir"],
                            capture_output=True, text=True).stdout.strip()
        for name in ("HEAD", "index"):
            os.utime(os.path.join(gd, name), (old, old))
        with mock.patch.object(worktree_sweep, "last_touched", return_value=old):
            self.sweep("--apply", "--idle", "7")
        self.assertFalse(os.path.exists(path))
        self.assertIn(branch, self.branches())

    def test_main_worktree_never_touched(self):
        out = self.sweep("--apply")
        self.assertNotIn(self.main + " ", out)
        self.assertTrue(os.path.isdir(self.main))

    def test_quiet_prints_only_summary(self):
        self.worktree("agent-d1")
        out = self.sweep("--quiet")
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("dry run", out)


if __name__ == "__main__":
    unittest.main()
