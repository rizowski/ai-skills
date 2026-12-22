"""Tests for worktree_sweep.py. Run with `python3 -m unittest` in this folder.

They build temp git repos with a bare remote and put a fake `gh` on PATH. The
fake answers `gh pr list` (one call, all PRs) and `gh repo view` from a JSON file, logs
every call, and can be told to fail or to hang.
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
import json, os, sys, time
args = sys.argv[1:]
d = os.environ["FAKE_GH_DIR"]
with open(os.path.join(d, "calls.log"), "a") as f:
    f.write(" ".join(args) + "\\n")
if os.path.exists(os.path.join(d, "gh-fail")):
    sys.exit(1)
if os.path.exists(os.path.join(d, "gh-hang")):
    time.sleep(5)
if args[:2] == ["repo", "view"]:
    print("acme")
    sys.exit(0)
if args[:2] == ["pr", "list"]:
    data = json.load(open(os.path.join(d, "prs.json")))
    out = []
    for branch, prs in data.items():
        for p in prs:
            owner = p.get("owner", "acme")
            out.append(dict(p, headRefName=branch, headRepositoryOwner={{"login": owner}}))
    print(json.dumps(out))
    sys.exit(0)
sys.exit(1)
"""


def git(cwd, *args):
    subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True)


def head_of(cwd):
    return subprocess.run(["git", "-C", cwd, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()


class RepoFixture(unittest.TestCase):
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
        self.state = os.path.join(self.tmp, "state")
        env = {"PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE_GH_DIR": self.tmp,
               "ORCHESTRATOR_STATE_DIR": self.state}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ignore(self, *patterns):
        """Ignore patterns in every worktree (the shared info/exclude file)."""
        with open(os.path.join(self.main, ".git", "info", "exclude"), "a") as f:
            f.write("\n".join(patterns) + "\n")

    def touch(self, path, *names):
        for name in names:
            full = os.path.join(path, name)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write("x")

    def gh_calls(self, prefix):
        with open(os.path.join(self.tmp, "calls.log")) as f:
            return [ln for ln in f.read().splitlines() if ln.startswith(prefix)]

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

    def age(self, root, days):
        """Set the mtime of every file, link and folder under root to DAYS days ago (links not followed)."""
        old = time.time() - days * 86400
        for dirpath, dirnames, filenames in os.walk(root):
            for n in filenames + dirnames:
                os.utime(os.path.join(dirpath, n), (old, old), follow_symlinks=False)
            os.utime(dirpath, (old, old))

    def lock(self, path, reason):
        git(self.main, "worktree", "lock", "--reason", reason, path)

    def lock_reason(self, path):
        trees = worktree_sweep.list_worktrees(self.main)
        return next(w["locked"] for w in trees if os.path.realpath(w["path"]) == os.path.realpath(path))

    def run_sweep(self, *args):
        """(exit code, stdout) without asserting the code."""
        self.set_prs()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = worktree_sweep.main_cli(["--repo", self.main, "--no-fetch", *args])
        return code, out.getvalue()

    def refs(self):
        return subprocess.run(["git", "-C", self.main, "for-each-ref", "--format=%(refname)"],
                              check=True, capture_output=True, text=True).stdout

    def symbolic_head(self, path):
        return subprocess.run(["git", "-C", path, "symbolic-ref", "-q", "HEAD"],
                              capture_output=True, text=True).stdout.strip()


class SweepTest(RepoFixture):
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

    def test_closed_pr_removed(self):
        path, _ = self.worktree("agent-a2", state="CLOSED")
        self.sweep("--apply")
        self.assertFalse(os.path.exists(path))

    def test_locked_tree_kept_by_default(self):
        path, _ = self.worktree("agent-l1", state="CLOSED")
        git(self.main, "worktree", "lock", "--reason", "claude agent pid 999999", path)
        out = self.sweep("--apply")
        self.assertIn("locked", out)
        self.assertIn("--include-locked", out)
        self.assertTrue(os.path.isdir(path))

    def test_include_locked_removes_dead_lock(self):
        path, _ = self.worktree("agent-l2", state="CLOSED")
        git(self.main, "worktree", "lock", "--reason", "claude agent pid 999999", path)
        self.sweep("--apply", "--include-locked")
        self.assertFalse(os.path.exists(path))

    def test_include_locked_keeps_live_pid_lock(self):
        path, _ = self.worktree("agent-l3", state="CLOSED")
        git(self.main, "worktree", "lock", "--reason", f"claude agent pid {os.getpid()}", path)
        out = self.sweep("--apply", "--include-locked")
        self.assertIn("live process", out)
        self.assertTrue(os.path.isdir(path))

    def test_ignored_env_keeps_tree_only_node_modules_removes(self):
        self.ignore("node_modules", ".env", "*.sqlite3", "dist", "*.log")
        path, _ = self.worktree("agent-i1")
        self.touch(path, "node_modules/pkg/index.js", "app/node_modules/x.js", "dist/a.js", "run.log")
        out = self.sweep("--apply")
        self.assertFalse(os.path.exists(path), out)  # only junk is ignored here
        path, _ = self.worktree("agent-i2")
        self.touch(path, "node_modules/pkg/index.js", ".env")
        out = self.sweep("--apply")
        self.assertTrue(os.path.isdir(path))
        self.assertIn("ignored path(s) not on the junk list: .env", out)
        self.assertTrue(os.path.exists(os.path.join(path, ".env")))

    def test_ignored_database_and_unknown_ignored_keep_tree(self):
        self.ignore("*.sqlite3", "secrets.txt", "dist")
        path, _ = self.worktree("agent-i3")
        self.touch(path, "dist/a.js", "local.sqlite3")
        self.assertIn("local.sqlite3", self.sweep("--apply"))
        os.remove(os.path.join(path, "local.sqlite3"))
        self.touch(path, "secrets.txt")
        self.assertIn("secrets.txt", self.sweep("--apply"))
        self.assertTrue(os.path.isdir(path))

    def test_junk_list_is_configurable_but_env_never_junk(self):
        self.ignore("cache-dir", ".env.local")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "config.json"), "w") as f:
            json.dump({"sweep_ignored_ok": ["cache-dir", ".env*"]}, f)
        path, _ = self.worktree("agent-i4")
        self.touch(path, "cache-dir/a", ".env.local")
        self.assertIn(".env.local", self.sweep("--apply"))
        os.remove(os.path.join(path, ".env.local"))
        self.sweep("--apply")
        self.assertFalse(os.path.exists(path))

    def test_pr_list_runs_once_for_all_worktrees(self):
        for n in ("agent-o1", "agent-o2", "agent-o3"):
            self.worktree(n)
        self.sweep()
        calls = self.gh_calls("pr list")
        self.assertEqual(len(calls), 1)
        self.assertIn("--state all --limit 300", calls[0])
        self.assertIn("headRepositoryOwner", calls[0])

    def test_pr_from_another_owner_does_not_count(self):
        path, branch = self.worktree("agent-f1")
        self.prs[branch][0]["owner"] = "someone-else"
        out = self.sweep("--apply")
        self.assertIn("no PR for the branch", out)
        self.assertTrue(os.path.isdir(path))

    def test_pr_with_matching_head_commit_wins(self):
        path, branch = self.worktree("agent-f2")
        head = head_of(path)
        # PR 9 is an older PR of the same name whose head (the base commit) does not contain HEAD.
        self.prs[branch] = [{"number": 9, "state": "OPEN", "headRefOid": head_of(self.main)},
                            {"number": 3, "state": "MERGED", "headRefOid": head}]
        out = self.sweep("--apply")
        self.assertIn("PR #3 merged", out)
        self.assertFalse(os.path.exists(path))

    def test_gh_timeout_keeps_everything(self):
        path, _ = self.worktree("agent-t1")
        open(os.path.join(self.tmp, "gh-hang"), "w").close()
        with mock.patch.object(worktree_sweep, "NET_TIMEOUT", 0.5):
            out = self.sweep("--apply")
        self.assertIn("PR state unknown", out)
        self.assertTrue(os.path.isdir(path))

    def test_budget_ran_out_exits_5(self):
        self.worktree("agent-t2")
        with contextlib.redirect_stderr(io.StringIO()):
            code = worktree_sweep.main_cli(["--repo", self.main, "--no-fetch", "--budget", "0.000001"])
        self.assertEqual(code, 5)

    def test_squash_merged_tree_and_branch_removed_when_pr_head_is_head(self):
        path, branch = self.worktree("agent-a3")
        git(self.main, "push", "-q", "origin", "--delete", branch)
        git(self.main, "fetch", "-q", "--prune", "origin")
        out = self.sweep("--apply")
        self.assertFalse(os.path.exists(path))
        self.assertNotIn(branch, self.branches())  # the merged PR head is HEAD: no work lost
        self.assertIn("branch deleted", out)

    def test_fetch_prunes_so_a_deleted_remote_branch_is_not_pushed(self):
        path, branch = self.worktree("agent-a3b")
        # a stale tracking ref must go: the sweep fetches with --prune (unless --no-fetch)
        git(os.path.join(self.tmp, "remote.git"), "branch", "-q", "-D", branch)
        self.set_prs()
        calls, real = [], worktree_sweep.git
        def spy(cwd, *args, **kw):
            calls.append(args)
            return real(cwd, *args, **kw)
        with mock.patch.object(worktree_sweep, "git", spy), contextlib.redirect_stdout(io.StringIO()):
            worktree_sweep.main_cli(["--repo", self.main])
        self.assertIn(("fetch", "--quiet", "--prune", "origin"), calls)
        self.assertNotIn("refs/remotes/origin/" + branch, self.refs())
        calls.clear()
        with mock.patch.object(worktree_sweep, "git", spy), contextlib.redirect_stdout(io.StringIO()):
            worktree_sweep.main_cli(["--repo", self.main, "--no-fetch"])
        self.assertFalse([c for c in calls if c[:1] == ("fetch",)])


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
        path, _ = self.worktree("agent-a6")
        open(os.path.join(self.tmp, "gh-fail"), "w").close()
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
        self.age(orphan, 3)  # files and folders past the 24-hour rule
        out = self.sweep("--apply")
        self.assertIn("ORPHAN", out)
        self.assertTrue(os.path.isdir(orphan))
        self.sweep("--apply", "--orphans")
        self.assertFalse(os.path.exists(orphan))

    def test_orphans_flag_needs_apply(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            worktree_sweep.main_cli(["--repo", self.main, "--orphans"])

    def test_idle_rule_keeps_branch(self):
        """Uses the real last_touched: an old commit, and old HEAD and index files."""
        branch = "worktree-agent-c1"
        path = os.path.join(self.main, ".claude", "worktrees", "agent-c1")
        git(self.main, "worktree", "add", "-q", "-b", branch, path)
        old = int(time.time() - 30 * 86400)
        with open(os.path.join(path, "c1.txt"), "w") as f:
            f.write("c1")
        git(path, "add", "c1.txt")
        stamp = f"@{old} +0000"
        subprocess.run(["git", "-C", path, "commit", "-q", "-m", "c1"], check=True, capture_output=True,
                       env=dict(os.environ, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp))
        git(path, "push", "-q", "origin", branch)
        self.prs[branch] = [{"number": 1, "state": "OPEN", "headRefOid": head_of(path)}]
        gd = subprocess.run(["git", "-C", path, "rev-parse", "--absolute-git-dir"],
                            capture_output=True, text=True).stdout.strip()
        for name in ("HEAD", "index"):
            os.utime(os.path.join(gd, name), (old, old))
        self.assertLess(worktree_sweep.last_touched(path, head_of(path)), time.time() - 29 * 86400)
        out = self.sweep("--apply", "--idle", "60")
        self.assertTrue(os.path.isdir(path), out)  # 30 days is under 60
        out = self.sweep("--apply", "--idle", "7")
        self.assertIn("idle 30 days", out)
        self.assertFalse(os.path.exists(path), out)
        self.assertIn(branch, self.branches())

    def test_main_worktree_never_touched(self):
        """A linked tree and a merged PR whose head is main: only the linked tree goes."""
        linked, _ = self.worktree("agent-m1")
        self.prs["main"] = [{"number": 2, "state": "MERGED", "headRefOid": head_of(self.main)}]
        out = self.sweep("--apply")
        self.assertFalse(os.path.exists(linked), out)
        self.assertNotIn(f"{self.main} [main]", out)
        self.assertTrue(os.path.isfile(os.path.join(self.main, "base.txt")))
        self.assertEqual(subprocess.run(["git", "-C", self.main, "symbolic-ref", "HEAD"], capture_output=True,
                                        text=True).stdout.strip(), "refs/heads/main")
        self.assertIn("main", self.branches())

    def test_quiet_prints_only_summary(self):
        self.worktree("agent-d1")
        out = self.sweep("--quiet")
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("dry run", out)


    # Orphans.

    def test_orphan_parent_of_registered_tree_kept(self):
        base = os.path.join(self.main, ".claude", "worktrees")
        nested = os.path.join(base, "feat", "x")
        git(self.main, "worktree", "add", "-q", "-b", "feat-x", nested)
        self.commit(nested, "work.txt")
        stale = os.path.join(base, "feat", "old")
        self.touch(stale, "a.txt")
        self.age(stale, 3)
        out = self.sweep("--apply", "--orphans")
        self.assertTrue(os.path.isfile(os.path.join(nested, "work.txt")), out)
        self.assertNotIn(os.path.join(base, "feat") + ":", out)
        self.assertFalse(os.path.exists(stale), out)

    def test_orphan_symlink_never_followed(self):
        precious = os.path.join(self.tmp, "precious")
        self.touch(precious, "keep.txt")
        base = os.path.join(self.main, ".claude", "worktrees")
        os.makedirs(base)
        os.symlink(precious, os.path.join(base, "link"))
        orphan = os.path.join(base, "agent-old")
        self.touch(orphan, "a.txt")
        os.symlink(precious, os.path.join(orphan, "inner-link"))
        self.age(orphan, 3)
        out = self.sweep("--apply", "--orphans")
        self.assertTrue(os.path.isfile(os.path.join(precious, "keep.txt")))
        self.assertNotIn("link: removed", out)
        self.assertFalse(os.path.lexists(orphan), out)
        self.assertIn("orphan folders 1 (1 removed)", out)

    def test_symlinked_claude_folder_never_deletes_registered_tree(self):
        outside = os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(outside, "worktrees"))
        os.symlink(outside, os.path.join(self.main, ".claude"))
        path, _ = self.worktree("agent-y1", state="OPEN")
        self.age(path, 3)
        out = self.sweep("--apply", "--orphans")
        self.assertTrue(os.path.isfile(os.path.join(path, "agent-y1.txt")), out)
        self.assertNotIn("agent-y1 (", out)
        self.assertIn("symlink, never followed", out)

    def test_done_lock_reason_matches_only_the_agent_id(self):
        path, _ = self.worktree("agent-y2", state=None)
        self.lock(path, f"claude agent abc123 (pid {os.getpid()} start 0)")
        code, out = self.run_sweep("--done", str(os.getpid()))
        self.assertEqual(code, 6, out)
        code, out = self.run_sweep("--done", "abc123")
        self.assertEqual(code, 0, out)

    def test_recent_orphan_kept_and_described(self):
        orphan = os.path.join(self.main, ".claude", "worktrees", "agent-new")
        self.touch(orphan, "a.txt", "sub/b.txt")
        out = self.sweep("--apply", "--orphans")
        self.assertTrue(os.path.isdir(orphan))
        self.assertIn("modified in the last 24 hours", out)
        self.assertIn("2 file(s)", out)


    # Locks and --done.



    def test_session_lock_keeps_tree_in_general_sweep(self):
        path, _ = self.worktree("agent-s1", state=None)
        self.lock(path, f"claude agent s1 (pid {os.getpid()} start 0)")
        out = self.sweep("--apply")
        self.assertIn("locked", out)
        self.assertTrue(os.path.isdir(path))

    def test_done_removes_finished_locked_tree_without_gh(self):
        path, branch = self.worktree("agent-s2", state=None)
        self.lock(path, f"claude agent s2 (pid {os.getpid()} start 0)")
        code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 0, out)
        self.assertIn("REMOVED", out)
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "calls.log")))  # no gh call

    def test_done_by_agent_id(self):
        path, _ = self.worktree("agent-s3", state=None)
        code, out = self.run_sweep("--apply", "--done", "s3")
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(path))

    def test_done_dry_run_changes_nothing(self):
        path, _ = self.worktree("agent-s4", state=None)
        code, out = self.run_sweep("--done", path)
        self.assertEqual(code, 0, out)
        self.assertIn("REMOVE ", out)
        self.assertTrue(os.path.isdir(path))

    def test_done_keeps_unpushed_and_lock(self):
        path, _ = self.worktree("agent-s5", state="OPEN", push=False)
        reason = f"claude agent s5 (pid {os.getpid()} start 0)"
        self.lock(path, reason)
        code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 6, out)
        self.assertIn("not on any remote-tracking ref", out)
        self.assertTrue(os.path.isdir(path))
        self.assertEqual(self.lock_reason(path), reason)

    def test_done_keeps_dirty(self):
        path, _ = self.worktree("agent-s6", state=None)
        self.touch(path, "scratch.txt")
        code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 6)
        self.assertIn("uncommitted or untracked", out)
        self.assertTrue(os.path.isdir(path))

    def test_done_keeps_busy_or_unknown(self):
        path, _ = self.worktree("agent-s7", state=None)
        for cwds in ([os.path.join(path, "sub")], None):
            with mock.patch.object(worktree_sweep, "busy_dirs", return_value=cwds):
                code, out = self.run_sweep("--apply", "--done", path)
            self.assertEqual(code, 6, out)
            self.assertTrue(os.path.isdir(path))

    def test_done_unknown_name_and_main_refused(self):
        code, out = self.run_sweep("--apply", "--done", "nope", self.main)
        self.assertEqual(code, 6)
        self.assertIn("no linked worktree matches", out)
        self.assertIn("main worktree", out)
        self.assertTrue(os.path.isdir(self.main))

    def test_done_rejects_general_flags(self):
        for extra in (["--idle", "3"], ["--orphans"], ["--include-locked"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                worktree_sweep.main_cli(["--repo", self.main, "--apply", "--done", "x", *extra])

    def test_lock_pid_reused_when_start_differs(self):
        me = os.getpid()
        with mock.patch.object(worktree_sweep, "process_start", return_value=1_700_000_000.0):
            self.assertFalse(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me} start 1600000000)"))
            self.assertFalse(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me} start 1600000000000)"))
            self.assertTrue(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me} start 1700000000)"))
            self.assertTrue(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me} start 1700000000500)"))
            self.assertTrue(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me} start ???)"))
            self.assertTrue(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me} start 1000)"))
            self.assertTrue(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me} start 99999999999999999)"))
            self.assertTrue(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me})"))
        with mock.patch.object(worktree_sweep, "process_start", return_value=None):
            self.assertTrue(worktree_sweep.lock_pid_alive(f"claude agent a (pid {me} start 1600000000)"))
        self.assertFalse(worktree_sweep.lock_pid_alive("claude agent a (pid 999999 start 1)"))

    def test_include_locked_removes_reused_pid_lock(self):
        path, _ = self.worktree("agent-s8", state="CLOSED")
        self.lock(path, f"claude agent s8 (pid {os.getpid()} start 1600000000)")
        self.sweep("--apply", "--include-locked")
        self.assertFalse(os.path.exists(path))


    # Branch deletion.

    def test_closed_pr_branch_kept_when_head_on_no_remote_ref(self):
        path, branch = self.worktree("agent-k1", state="CLOSED")
        git(self.main, "push", "-q", "origin", "--delete", branch)
        git(self.main, "fetch", "-q", "--prune", "origin")
        out = self.sweep("--apply")
        self.assertFalse(os.path.exists(path), out)
        self.assertIn(branch, self.branches())
        self.assertIn("branch kept", out)

    def test_branch_deleted_when_head_in_default_branch(self):
        path, branch = self.worktree("agent-k2", state="MERGED")
        git(self.main, "merge", "-q", "--ff-only", branch)
        git(self.main, "push", "-q", "origin", "main", f":{branch}")
        git(self.main, "fetch", "-q", "--prune", "origin")
        out = self.sweep("--apply")
        self.assertFalse(os.path.exists(path), out)
        self.assertNotIn(branch, self.branches())

    def test_done_deletes_branch_only_when_pushed(self):
        path, branch = self.worktree("agent-k3", state=None)
        code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 0, out)
        self.assertNotIn(branch, self.branches())


    # PR match.

    def test_follow_up_commit_after_merge_kept(self):
        path, branch = self.worktree("agent-p1", state="MERGED")
        self.commit(path, "follow-up.txt")
        git(path, "push", "-q", "origin", branch)
        out = self.sweep("--apply")
        self.assertTrue(os.path.isdir(path), out)
        self.assertIn("no PR for the local HEAD", out)
        self.assertIn(branch, self.branches())

    def test_reused_branch_name_fresh_from_main_kept(self):
        old, branch = self.worktree("agent-p2", state="MERGED")
        git(self.main, "worktree", "remove", old)
        git(self.main, "branch", "-D", branch)
        self.commit(self.main, "later.txt")
        git(self.main, "push", "-q", "origin", "main")
        path = os.path.join(self.main, ".claude", "worktrees", "agent-p2b")
        git(self.main, "worktree", "add", "-q", "-b", branch, path)
        git(path, "push", "-q", "-f", "origin", branch)
        out = self.sweep("--apply")
        self.assertTrue(os.path.isdir(path), out)
        self.assertIn(branch, self.branches())

    def test_linked_tree_on_default_branch_never_judged(self):
        git(self.main, "checkout", "-q", "--detach")
        path = os.path.join(self.main, ".claude", "worktrees", "on-main")
        git(self.main, "worktree", "add", "-q", path, "main")
        self.prs["main"] = [{"number": 5, "state": "MERGED", "headRefOid": head_of(path)}]
        out = self.sweep("--apply")
        self.assertTrue(os.path.isdir(path), out)
        self.assertIn("default branch", out)
        self.assertIn("main", self.branches())

    def test_pr_head_descendant_applies_after_fetching_pull_ref(self):
        path, branch = self.worktree("agent-p4", state=None)
        clone = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", "-b", branch, os.path.join(self.tmp, "remote.git"), clone], check=True)
        git(clone, "config", "user.email", "t@example.com")
        git(clone, "config", "user.name", "T")
        self.commit(clone, "review-fix.txt")
        git(clone, "push", "-q", "origin", "HEAD:refs/pull/7/head")
        later = head_of(clone)
        self.prs[branch] = [{"number": 7, "state": "MERGED", "headRefOid": later}]
        self.set_prs()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = worktree_sweep.main_cli(["--repo", self.main, "--apply"])
        self.assertEqual(code, 0)
        self.assertIn("PR #7 merged", out.getvalue())
        self.assertFalse(os.path.exists(path))

    def test_unverifiable_pr_head_keeps(self):
        path, branch = self.worktree("agent-p5", state=None)
        self.prs[branch] = [{"number": 8, "state": "MERGED", "headRefOid": "ab" * 20}]
        out = self.sweep("--apply")  # --no-fetch: the pull ref is not fetched
        self.assertTrue(os.path.isdir(path), out)
        self.assertIn("PR state unknown", out)


    # remove() leaves a refused tree exactly as it was.


    def test_refused_removal_restores_lock_and_branch(self):
        path, branch = self.worktree("agent-r1", state=None)
        reason = f"claude agent r1 (pid {os.getpid()} start 0)"
        self.lock(path, reason)
        self.touch(path, "untracked.txt")  # git worktree remove refuses this without --force
        with mock.patch.object(worktree_sweep, "why_not_clean", return_value=None):
            code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 6, out)
        self.assertIn("refused", out)
        self.assertTrue(os.path.isfile(os.path.join(path, "untracked.txt")))
        self.assertEqual(self.symbolic_head(path), f"refs/heads/{branch}")
        self.assertEqual(self.lock_reason(path), reason)

    def test_refused_removal_does_not_detach(self):
        path, branch = self.worktree("agent-r2", state="MERGED")
        self.touch(path, "untracked.txt")
        with mock.patch.object(worktree_sweep, "why_not_clean", return_value=None):
            out = self.sweep("--apply")
        self.assertIn("refused", out)
        self.assertEqual(self.symbolic_head(path), f"refs/heads/{branch}")
        self.assertFalse(self.lock_reason(path))


    # Review round 3.

    def own_start_utc(self):
        """This process's start time in the ctime form, in UTC, as Claude Code writes it."""
        return subprocess.run(["ps", "-o", "lstart=", "-p", str(os.getpid())], check=True, capture_output=True,
                              text=True, env=dict(os.environ, LC_ALL="C", TZ="UTC")).stdout.strip()

    def test_utc_lock_start_is_live_on_a_non_utc_machine(self):
        old = os.environ.get("TZ")
        def restore():
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)
        os.environ["TZ"] = "America/Denver"
        time.tzset()
        reason = f"claude agent agent-t1 (pid {os.getpid()} start {self.own_start_utc()})"
        self.assertTrue(worktree_sweep.lock_pid_alive(reason))
        self.assertEqual(worktree_sweep.parse_start("Thu Jan  1 00:00:00 1970"), 0)

    def test_done_accepts_merged_pr_head_after_remote_branch_deleted(self):
        path, branch = self.worktree("agent-q1", state="MERGED")
        git(self.main, "push", "-q", "origin", "--delete", branch)
        git(self.main, "fetch", "-q", "--prune", "origin")
        code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(path))
        self.assertNotIn(branch, self.branches())

    def test_done_keeps_work_on_no_remote_ref_and_in_no_pr_head(self):
        for state in ("OPEN", None):
            path, branch = self.worktree(f"agent-q2{state}", state=state, push=False)
            code, out = self.run_sweep("--apply", "--done", path)
            self.assertEqual(code, 6, out)
            self.assertTrue(os.path.isdir(path))
            self.assertIn(branch, self.branches())

    def test_done_keeps_when_gh_fails_and_head_is_unpushed(self):
        path, _ = self.worktree("agent-q3", state="MERGED", push=False)
        open(os.path.join(self.tmp, "gh-fail"), "w").close()
        code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 6, out)
        self.assertIn("gh failed", out)
        self.assertTrue(os.path.isdir(path))

    def test_done_removes_closed_pr_tree_but_keeps_its_branch(self):
        path, branch = self.worktree("agent-q4", state="CLOSED")
        git(self.main, "push", "-q", "origin", "--delete", branch)
        git(self.main, "fetch", "-q", "--prune", "origin")
        code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(path), out)
        self.assertIn(branch, self.branches())  # closed, not merged: the branch holds the commits
        self.assertIn("branch kept", out)

    def test_done_keeps_a_lock_that_is_not_claude_codes(self):
        path, _ = self.worktree("agent-q5", state=None)
        self.lock(path, "on a USB disk")
        code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 6, out)
        self.assertIn("locked by something other than a Claude Code agent (on a USB disk)", out)
        self.assertTrue(os.path.isdir(path))
        self.assertEqual(self.lock_reason(path), "on a USB disk")

    def test_refused_removal_restores_the_exact_lock_text(self):
        path, _ = self.worktree("agent-q6", state=None)
        reason = f'claude agent agent-q6 (pid {os.getpid()} start 0) "quoted" caf\u00e9'
        self.lock(path, reason)
        self.touch(path, "untracked.txt")
        with mock.patch.object(worktree_sweep, "why_not_clean", return_value=None):
            code, out = self.run_sweep("--apply", "--done", path)
        self.assertEqual(code, 6, out)
        with open(os.path.join(self.main, ".git", "worktrees", "agent-q6", "locked"), encoding="utf-8") as f:
            self.assertEqual(f.read().rstrip("\n"), reason)

    def test_done_same_tree_named_twice_is_one_target(self):
        path, _ = self.worktree("agent-q7", state=None)
        for extra in ([], ["--apply"]):
            code, out = self.run_sweep(*extra, "--done", path, "agent-q7")
            self.assertEqual(code, 0, out)
            self.assertIn("1 remov", out.splitlines()[-1])
        self.assertFalse(os.path.exists(path))

    def test_orphan_with_fresh_folder_mtime_kept(self):
        orphan = os.path.join(self.main, ".claude", "worktrees", "agent-q8")
        self.touch(orphan, "a.txt", "sub/b.txt")
        self.age(orphan, 3)
        os.remove(os.path.join(orphan, "sub", "b.txt"))  # only the folder's mtime changes
        os.utime(os.path.join(orphan, "sub"), None)
        out = self.sweep("--apply", "--orphans")
        self.assertTrue(os.path.isdir(orphan), out)
        self.assertIn("modified in the last 24 hours", out)
        self.age(orphan, 3)
        os.utime(orphan, None)  # the root folder alone
        out = self.sweep("--apply", "--orphans")
        self.assertTrue(os.path.isdir(orphan), out)


def out_of(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True).stdout


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


OLD_DAYS = 30


class StaleFixture(RepoFixture):
    """Agent trees whose commits, HEAD reflog, creation and files are all OLD_DAYS old."""

    def setUp(self):
        stamp = f"@{int(time.time()) - OLD_DAYS * 86400} +0000"
        dates = mock.patch.dict(os.environ, {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
        dates.start()
        self.addCleanup(dates.stop)
        super().setUp()

    def agent(self, name="agent-a1", branch=True, path=None):
        """A worktree with a pushed HEAD (the base commit), detached when branch is False."""
        path = path or os.path.join(self.main, ".claude", "worktrees", name)
        extra = ["-b", f"worktree-{name}"] if branch else ["--detach"]
        git(self.main, "worktree", "add", "-q", *extra, path)
        return path

    def gitdir(self, path):
        return out_of(path, "rev-parse", "--absolute-git-dir").strip()

    def old(self, path, days=OLD_DAYS):
        """Make the files and the creation of the tree look DAYS old. The commit and reflog
        times are old already (see setUp). HEAD and index mtimes stay fresh: they do not count."""
        self.age(path, days)
        stamp = time.time() - days * 86400
        os.utime(os.path.join(self.gitdir(path), "commondir"), (stamp, stamp))

    def git_an_hour_ago(self, path, *args):
        """A git command whose reflog entry is one hour old."""
        stamp = f"@{int(time.time()) - 3600} +0000"
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": stamp}):
            git(path, *args)

    def stale(self, *args, code=0):
        got, out = self.run_sweep("--stale", "1", *args)
        self.assertEqual(got, code, out)
        return out

    def apply(self):
        return self.stale("--apply")

    def rev(self, name):
        return out_of(self.main, "rev-parse", name).strip()

    def show(self, spec):
        return out_of(self.main, "show", spec)

    def exists(self, branch):
        return branch in self.branches()

    def files_of(self, ref):
        return out_of(self.main, "ls-tree", "-r", "--name-only", ref).split()

    def read(self, path):
        with open(path) as f:
            return f.read()

    def state_of_repo(self):
        return (self.refs(), out_of(self.main, "for-each-ref"), out_of(self.main, "worktree", "list", "--porcelain"))

    def assert_kept(self, path, *texts):
        out = self.apply()
        self.assertTrue(os.path.isdir(path), out)
        self.assertIn("KEEP", out)
        for text in texts:
            self.assertIn(text, out)
        return out


class StaleTest(StaleFixture):
    def test_dirty_tree_is_rescued_then_removed(self):
        tree = self.agent()
        write(os.path.join(tree, "base.txt"), "edited\n")
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        head = head_of(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertEqual(self.show("rescue/agent-a1:new.txt"), "draft\n")
        self.assertEqual(self.show("rescue/agent-a1:base.txt"), "edited\n")
        self.assertEqual(self.rev("rescue/agent-a1^"), head)
        message = self.show("rescue/agent-a1").split("diff --git")[0]
        self.assertIn("agent-a1", message)
        self.assertIn(time.strftime("%Y-%m-%d"), message)
        self.assertIn("rescue/agent-a1", out)
        self.assertIn("removed 1, rescued 1, kept 0", out)
        self.assertIn("worktree-agent-a1", self.branches())  # never deletes a branch

    def test_deleted_and_staged_ignored_files_are_rescued(self):
        self.ignore("*.gen")
        tree = self.agent()
        os.remove(os.path.join(tree, "base.txt"))
        write(os.path.join(tree, "forced.gen"), "keep me\n")
        git(tree, "add", "-f", "forced.gen")
        write(os.path.join(tree, "dir with space/caf\u00e9.txt"), "x\n")
        self.old(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertEqual(self.show("rescue/agent-a1:forced.gen"), "keep me\n")
        self.assertNotIn("base.txt", self.files_of("rescue/agent-a1"))
        self.assertEqual(self.show("rescue/agent-a1:dir with space/caf\u00e9.txt"), "x\n")

    def test_clean_pushed_tree_needs_no_rescue(self):
        tree = self.agent()
        self.old(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertFalse([b for b in self.branches() if b.startswith("rescue/")])
        self.assertIn("removed 1, rescued 0, kept 0", out)

    def test_detached_unpushed_commit_survives(self):
        tree = self.agent(branch=False)
        self.commit(tree, "work.txt")
        head = head_of(tree)
        self.old(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertEqual(self.rev("rescue/agent-a1"), head)

    def test_unpushed_commit_on_a_branch_needs_no_rescue(self):
        tree = self.agent()
        self.commit(tree, "work.txt")
        head = head_of(tree)
        self.old(tree)
        self.apply()
        self.assertFalse(os.path.exists(tree))
        self.assertEqual(self.rev("worktree-agent-a1"), head)
        self.assertFalse(self.exists("rescue/agent-a1"))

    def test_existing_rescue_branch_is_untouched(self):
        git(self.main, "branch", "rescue/agent-a1", "HEAD")
        old = self.rev("rescue/agent-a1")
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        self.apply()
        self.assertEqual((self.rev("rescue/agent-a1"), self.exists("rescue/agent-a1-2")), (old, True))
        self.assertFalse(os.path.exists(tree))

    def test_all_rescue_names_taken_keeps_the_tree(self):
        for suffix in ["", *[f"-{n}" for n in range(2, 10)]]:
            git(self.main, "branch", f"rescue/agent-a1{suffix}", "HEAD")
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        self.assert_kept(tree, "rescue failed")

    def test_the_same_rescue_is_not_made_twice(self):
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        wt = worktree_sweep.list_worktrees(self.main)[1]
        self.assertEqual(worktree_sweep.rescue(wt), ("rescue/agent-a1", None))
        self.assertEqual(worktree_sweep.rescue(wt), ("rescue/agent-a1", None))
        self.assertFalse(self.exists("rescue/agent-a1-2"))

    def test_rescue_needs_no_identity_runs_no_hook_and_leaves_the_tree_alone(self):
        tree = self.agent()
        write(os.path.join(tree, "base.txt"), "staged\n")
        git(tree, "add", "base.txt")
        write(os.path.join(tree, "new.txt"), "draft\n")
        git(self.main, "config", "--unset", "user.email")
        git(self.main, "config", "--unset", "user.name")
        git(self.main, "config", "user.useConfigOnly", "true")
        git(self.main, "config", "commit.gpgsign", "true")
        git(self.main, "config", "gpg.program", "false")
        ran = os.path.join(self.tmp, "hook-ran")
        for name in ("pre-commit", "post-index-change", "reference-transaction"):
            hook = os.path.join(self.main, ".git", "hooks", name)
            write(hook, f"#!/bin/sh\ntouch '{ran}'\n")
            os.chmod(hook, 0o755)
        self.old(tree)
        index = os.path.join(self.gitdir(tree), "index")
        with open(index, "rb") as f:
            before = f.read()
        config = self.read(os.path.join(self.main, ".git", "config"))
        wt = worktree_sweep.list_worktrees(self.main)[1]
        with mock.patch.dict(os.environ, {"HOME": os.path.join(self.tmp, "nohome"),
                                          "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}):
            self.assertEqual(worktree_sweep.rescue(wt), ("rescue/agent-a1", None))
        with open(index, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self.read(os.path.join(self.main, ".git", "config")), config)
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(out_of(tree, "--no-optional-locks", "status", "--porcelain").splitlines(),
                         ["M  base.txt", "?? new.txt"])
        self.assertEqual(self.show("rescue/agent-a1:base.txt"), "staged\n")

    def test_rescue_that_cannot_be_verified_keeps_the_tree(self):
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        with mock.patch.object(worktree_sweep, "tree_holds", return_value=False):
            self.assert_kept(tree, "rescue failed")

    # Candidates.

    def test_is_agent_tree(self):
        root = os.path.join(self.tmp, "r")
        for yes in (".claude/worktrees/agent-x", ".claude/worktrees/the-monorepo/agent-x",
                    ".claude/worktrees/agent-tools/agent-x",
                    ".claude/worktrees/agent-a/.claude/worktrees/agent-b"):
            self.assertTrue(worktree_sweep.is_agent_tree(os.path.join(root, yes)), yes)
        for no in (".claude/worktrees/preview", ".claude/worktrees/agent-x/preview", "worktrees/agent-x",
                   ".claude/agent-x", "claude/worktrees/agent-x", ".claude/x/worktrees/agent-x", "repo-preview"):
            self.assertFalse(worktree_sweep.is_agent_tree(os.path.join(root, no)), no)

    def test_folder_below_an_agent_tree_is_not_an_agent_tree(self):
        tree = self.agent()
        below = os.path.join(tree, "src", "agent-runtime")
        os.makedirs(below)
        self.assertFalse(worktree_sweep.is_agent_tree(below))

    def test_agent_tree_deeper_under_a_claude_worktrees_folder_is_removed(self):
        base = os.path.join(self.tmp, "home", ".claude", "worktrees", "repo")
        path = self.agent("agent-h1", path=os.path.join(base, "agent-h1"))
        preview = self.agent("preview", path=os.path.join(base, "preview"))
        self.old(path)
        self.old(preview)
        out = self.apply()
        self.assertFalse(os.path.exists(path), out)
        self.assertTrue(os.path.isdir(preview), out)

    # What counts as a sign of work.

    def test_git_status_that_refreshes_the_index_does_not_keep(self):
        tree = self.agent()
        self.old(tree)
        index = os.path.join(self.gitdir(tree), "index")
        stamp = time.time() - OLD_DAYS * 86400
        os.utime(index, (stamp, stamp))
        os.utime(os.path.join(tree, "base.txt"))
        git(tree, "status")
        self.assertGreater(os.stat(index).st_mtime, time.time() - 3600)
        os.utime(os.path.join(self.gitdir(tree), "HEAD"))
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)

    def test_fresh_worktree_of_an_old_commit_is_kept(self):
        tree = self.agent()  # commit and reflog are old; only the creation is new
        self.age(tree, OLD_DAYS)
        self.assert_kept(tree, "worked on 0 h ago")

    def test_checkout_an_hour_ago_keeps(self):
        tree = self.agent()
        self.old(tree)
        self.git_an_hour_ago(tree, "checkout", "-q", "--detach")
        self.old(tree)
        self.assert_kept(tree, "worked on 1 h ago")

    def test_reset_an_hour_ago_keeps(self):
        tree = self.agent()
        self.commit(tree, "work.txt")
        self.old(tree)
        self.git_an_hour_ago(tree, "reset", "-q", "--hard", "HEAD~1")
        self.old(tree)
        self.assert_kept(tree, "worked on 1 h ago")

    def test_file_deleted_an_hour_ago_keeps(self):
        tree = self.agent()
        write(os.path.join(tree, "sub", "a.txt"), "a")
        git(tree, "add", "sub")
        git(tree, "commit", "-q", "-m", "sub")
        write(os.path.join(tree, "sub", "b.txt"), "b")
        os.remove(os.path.join(tree, "sub", "a.txt"))
        self.old(tree)
        hour = time.time() - 3600
        os.utime(os.path.join(tree, "sub"), (hour, hour))
        self.assert_kept(tree, "worked on 1 h ago")

    def test_neither_commit_nor_reflog_time_gives_no_time(self):
        tree = self.agent()
        self.assertIsNotNone(worktree_sweep.stale_since(tree, head_of(tree)))
        os.remove(os.path.join(self.gitdir(tree), "logs", "HEAD"))
        self.assertIsNotNone(worktree_sweep.stale_since(tree, head_of(tree)))
        self.assertIsNone(worktree_sweep.stale_since(tree, "1" * 40))

    def test_user_worktree_is_never_a_candidate(self):
        preview = self.agent("preview", path=os.path.join(self.tmp, "repo-preview"))
        named = self.agent("named", path=os.path.join(self.main, ".claude", "worktrees", "named"))
        self.old(preview)
        self.old(named)
        out = self.apply()
        self.assertTrue(os.path.isdir(preview) and os.path.isdir(named), out)
        self.assertNotIn("repo-preview", out)
        self.assertIn("removed 0, rescued 0, kept 0", out)

    def test_no_gh_call_no_orphan_and_no_prune(self):
        orphan = os.path.join(self.main, ".claude", "worktrees", "agent-gone")
        os.makedirs(orphan)
        self.age(orphan, OLD_DAYS)
        missing = self.agent("agent-missing", branch=False)
        shutil.rmtree(missing)
        tree = self.agent()
        self.old(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "calls.log")), out)
        self.assertTrue(os.path.isdir(orphan))
        self.assertNotIn("ORPHAN", out)
        self.assertIn("agent-missing", out_of(self.main, "worktree", "list"))  # not pruned

    def test_file_edited_an_hour_ago_keeps_the_tree(self):
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        hour = time.time() - 3600
        os.utime(os.path.join(tree, "new.txt"), (hour, hour))
        self.assert_kept(tree, "worked on")

    def test_fresh_deletion_keeps_the_tree(self):
        tree = self.agent()
        self.old(tree)
        os.remove(os.path.join(tree, "base.txt"))
        self.assert_kept(tree, "worked on")

    def test_no_readable_time_keeps_the_tree(self):
        tree = self.agent()
        self.old(tree)
        with mock.patch.object(worktree_sweep, "stale_since", return_value=None):
            self.assert_kept(tree, "cannot tell when")

    def test_agent_lock_with_a_live_pid_does_not_keep(self):
        tree = self.agent()
        self.old(tree)
        self.lock(tree, f"claude agent agent-a1 (pid {os.getpid()} start 0)")
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)

    def test_other_locks_keep(self):
        tree = self.agent()
        self.old(tree)
        self.lock(tree, "on a USB disk")
        self.assert_kept(tree, "locked by something other")
        git(self.main, "worktree", "unlock", tree)
        git(self.main, "worktree", "lock", tree)
        self.assert_kept(tree, "locked by something other")

    def test_process_inside_or_no_lsof_keeps(self):
        tree = self.agent()
        self.old(tree)
        with mock.patch.object(worktree_sweep, "busy_dirs", return_value=[os.path.join(tree, "sub")]):
            self.assert_kept(tree, "working directory inside")
        with mock.patch.object(worktree_sweep, "busy_dirs", return_value=None):
            self.assert_kept(tree, "lsof failed")

    def test_stale_goes_with_no_other_mode(self):
        for extra in (["--done", "x"], ["--idle", "1"], ["--include-locked"], ["--apply", "--orphans"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
                worktree_sweep.main_cli(["--repo", self.main, "--stale", "1", *extra])
            self.assertEqual(stop.exception.code, 2)
        for days in ("-1", "nan"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                worktree_sweep.main_cli(["--repo", self.main, "--stale", days])

    def test_dry_run_changes_nothing(self):
        dirty = self.agent("agent-a1")
        write(os.path.join(dirty, "new.txt"), "draft\n")
        detached = self.agent("agent-a2", branch=False)
        self.commit(detached, "work.txt")
        for tree in (dirty, detached):
            self.old(tree)
        os.utime(os.path.join(dirty, "base.txt"))  # a stale stat: a plain status would rewrite the index
        stamp = time.time() - OLD_DAYS * 86400
        index = os.path.join(self.gitdir(dirty), "index")
        os.utime(index, (stamp, stamp))
        before = self.state_of_repo(), os.stat(index).st_mtime_ns
        out = self.stale()
        self.assertEqual((self.state_of_repo(), os.stat(index).st_mtime_ns), before)
        self.assertTrue(os.path.isdir(dirty) and os.path.isdir(detached))
        self.assertIn("2 removable, 2 of them after a rescue, 0 kept", out)
        self.assertIn("rescue/agent-a2", out)

    def test_oldest_tree_goes_first(self):
        newer, older = self.agent("agent-a1"), self.agent("agent-a2")
        self.old(newer)
        self.old(older, 60)
        real = worktree_sweep.stale_since
        stamp = time.time() - 60 * 86400
        with mock.patch.object(worktree_sweep, "stale_since",
                               lambda p, h: real(p, h) if p == newer else stamp):
            out = self.stale()
        self.assertLess(out.index("agent-a2"), out.index("agent-a1 "))

    # The slow walk and the budget.

    def test_only_a_tree_that_would_go_is_walked(self):
        self.ignore("*.secret")
        fresh, secret = self.agent("agent-a1"), self.agent("agent-a2")
        write(os.path.join(fresh, "new.txt"), "x")
        self.touch(secret, "a.secret")
        self.old(fresh)
        self.old(secret)
        os.utime(os.path.join(fresh, "new.txt"))
        with mock.patch.object(worktree_sweep, "nested_repo", return_value=None) as walk:
            self.apply()
        self.assertEqual(walk.call_count, 0)

    def position_files(self):
        folder = os.path.join(self.state, "stale-sweep")
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    def kept_in_front(self):
        """Four trees that always stay, all older than one that can go."""
        self.ignore("*.secret")
        kept = []
        for n in range(4):
            tree = self.agent(f"agent-k{n}")
            self.touch(tree, "a.secret")
            self.old(tree)
            kept.append(tree)
        last = self.agent("agent-z9")
        self.old(last)
        stamp = {p: time.time() - (50 - n) * 86400 for n, p in enumerate([*kept, last])}
        order = mock.patch.object(worktree_sweep, "stale_since", lambda p, h: stamp[p])
        order.start()
        self.addCleanup(order.stop)
        real = worktree_sweep.inspect

        def slow(*args):
            time.sleep(1)
            return real(*args)

        for name, value in (("inspect", slow), ("busy_dirs", lambda: [])):
            patcher = mock.patch.object(worktree_sweep, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return kept, last

    def test_a_small_budget_continues_where_it_stopped(self):
        kept, last = self.kept_in_front()
        for _ in range(6):
            code, out = self.run_sweep("--stale", "1", "--apply", "--budget", "4")
            if not os.path.exists(last):
                break
        self.assertFalse(os.path.exists(last), out)
        self.assertTrue(all(os.path.isdir(t) for t in kept))
        code, out = self.run_sweep("--stale", "1", "--apply")  # a whole pass forgets the position
        self.assertEqual(code, 0, out)
        self.assertIn("kept 4", out)
        self.assertEqual(self.position_files(), [])

    def test_a_dry_run_looks_at_every_tree_and_moves_no_position(self):
        kept, last = self.kept_in_front()
        self.run_sweep("--stale", "1", "--apply", "--budget", "3")
        (name,) = self.position_files()
        before = self.read(os.path.join(self.state, "stale-sweep", name))
        out = self.stale()
        self.assertIn("1 removable, 0 of them after a rescue, 4 kept", out)
        self.assertLess(out.index("agent-k0"), out.index("agent-z9"))
        self.run_sweep("--stale", "1", "--budget", "2")
        self.assertEqual(self.read(os.path.join(self.state, "stale-sweep", name)), before)

    def test_a_tree_larger_than_the_budget_does_not_block_the_rest(self):
        big, small = self.agent("agent-a1"), self.agent("agent-a2")
        self.old(big, 60)
        self.old(small)
        real_inspect, real_since = worktree_sweep.inspect, worktree_sweep.stale_since

        def slow(main, path, *args):
            if path == big:
                time.sleep(4)
            return real_inspect(main, path, *args)

        with mock.patch.object(worktree_sweep, "inspect", slow), \
                mock.patch.object(worktree_sweep, "stale_since",
                                  lambda p, h: real_since(p, h) - (86400 if p == big else 0)):
            for _ in range(2):
                self.run_sweep("--stale", "1", "--apply", "--budget", "3")
        self.assertFalse(os.path.exists(small))

    # Ignored files.

    def test_own_env_file_keeps_the_tree(self):
        self.ignore(".env")
        write(os.path.join(self.main, ".env"), "A=1\n")
        tree = self.agent()
        write(os.path.join(tree, ".env"), "A=2\n")
        self.old(tree)
        self.assert_kept(tree, "differ from the main checkout: .env")
        write(os.path.join(tree, ".env"), "A=1\n")
        self.old(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertFalse(self.exists("rescue/agent-a1"))

    def test_other_ignored_file_keeps_and_junk_and_worker_pids_go(self):
        self.ignore("node_modules/", "*.secret", ".worker-pids/", "local/")
        tree = self.agent()
        self.touch(tree, "node_modules/p/i.js", ".worker-pids/123", "a.secret")
        self.old(tree)
        self.assert_kept(tree, "differ from the main checkout: a.secret")
        os.remove(os.path.join(tree, "a.secret"))
        self.touch(tree, "local/own.txt")
        self.old(tree)
        self.assert_kept(tree, "local/own.txt")
        self.touch(self.main, "local/own.txt")  # now equal to main's copy
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)

    def test_main_copy_that_links_into_the_tree_does_not_count(self):
        self.ignore(".env")
        tree = self.agent()
        write(os.path.join(tree, ".env"), "A=1\n")
        os.symlink(os.path.join(tree, ".env"), os.path.join(self.main, ".env"))
        self.old(tree)
        self.assert_kept(tree, ".env")

    def test_untracked_worker_pids_is_not_rescued(self):
        tree = self.agent()
        self.touch(tree, ".worker-pids/123")
        self.old(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertFalse(self.exists("rescue/agent-a1"))

    def test_ignored_files_never_enter_a_rescue(self):
        self.ignore(".env", "*.log")
        write(os.path.join(self.main, ".env"), "A=1\n")
        tree = self.agent()
        write(os.path.join(tree, ".env"), "A=1\n")
        self.touch(tree, "run.log", "new.txt")
        self.old(tree)
        self.apply()
        self.assertEqual(self.files_of("rescue/agent-a1"), ["base.txt", "new.txt"])

    def test_file_turned_folder_brings_no_ignored_file_into_the_rescue(self):
        self.ignore("*.log")
        tree = self.agent()
        os.remove(os.path.join(tree, "base.txt"))
        self.touch(tree, "base.txt/new.txt", "base.txt/run.log")
        self.old(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertEqual(self.files_of("rescue/agent-a1"), ["base.txt/new.txt"])

    # Untracked and tracked .env and database files.

    def test_untracked_env_equal_to_main_is_left_out_of_the_rescue(self):
        write(os.path.join(self.main, ".env"), "A=1\n")
        tree = self.agent()
        write(os.path.join(tree, ".env"), "A=1\n")
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertEqual(self.files_of("rescue/agent-a1"), ["base.txt", "new.txt"])

    def test_untracked_database_that_differs_keeps(self):
        tree = self.agent()
        self.touch(tree, "local.sqlite3", "new.txt")
        self.old(tree)
        self.assert_kept(tree, "local.sqlite3")
        self.assertFalse(self.exists("rescue/agent-a1"))

    def test_edited_tracked_env_keeps(self):
        self.commit(self.main, ".env.example")
        git(self.main, "push", "-q", "origin", "main")
        tree = self.agent()
        write(os.path.join(tree, ".env.example"), "changed\n")
        self.old(tree)
        self.assert_kept(tree, ".env.example")

    # States that a rescue commit cannot hold.

    def test_operation_in_progress_keeps(self):
        tree = self.agent()
        self.old(tree)
        head = head_of(tree)
        for name, what in (("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick"),
                           ("REVERT_HEAD", "revert"), ("BISECT_LOG", "bisect")):
            write(os.path.join(self.gitdir(tree), name), head + "\n")
            self.assert_kept(tree, f"a {what} is in progress")
            os.remove(os.path.join(self.gitdir(tree), name))
        for name in ("rebase-merge", "rebase-apply"):
            os.makedirs(os.path.join(self.gitdir(tree), name))
            self.assert_kept(tree, "a rebase is in progress")
            os.rmdir(os.path.join(self.gitdir(tree), name))

    def test_nested_repo_keeps(self):
        tree = self.agent()
        nested = os.path.join(tree, "vendor", "lib")
        subprocess.run(["git", "init", "-q", nested], check=True)
        self.old(tree)
        self.assert_kept(tree, "nested git repo or submodule: vendor/lib")

    def test_nested_repo_inside_junk_keeps(self):
        self.ignore("dist/")
        tree = self.agent()
        subprocess.run(["git", "init", "-q", os.path.join(tree, "dist", "pages")], check=True)
        self.old(tree)
        self.assert_kept(tree, "nested git repo or submodule")

    def test_initialized_submodule_keeps(self):
        lib = os.path.join(self.tmp, "lib")
        subprocess.run(["git", "init", "-q", "-b", "main", lib], check=True)
        git(lib, "config", "user.email", "t@example.com")
        git(lib, "config", "user.name", "T")
        self.commit(lib, "lib.txt")
        git(self.main, "-c", "protocol.file.allow=always", "submodule", "add", "-q", lib, "lib")
        git(self.main, "commit", "-q", "-m", "lib")
        git(self.main, "push", "-q", "origin", "main")
        tree = self.agent()
        git(tree, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
        self.old(tree)
        self.assert_kept(tree, "submodule")
        git(tree, "submodule", "deinit", "-q", "-f", "lib")  # its git folder stays with the tree
        self.old(tree)
        self.assert_kept(tree, "submodule")

    def test_hidden_index_flags_keep(self):
        for n, flag in enumerate(("--assume-unchanged", "--skip-worktree")):
            tree = self.agent(f"agent-f{n}")
            git(tree, "update-index", flag, "base.txt")
            write(os.path.join(tree, "base.txt"), "hidden\n")
            self.old(tree)
            self.assert_kept(tree, "hide changes")

    def test_staged_content_that_is_nowhere_else_keeps(self):
        tree = self.agent()
        write(os.path.join(tree, "base.txt"), "staged\n")
        git(tree, "add", "base.txt")
        write(os.path.join(tree, "base.txt"), "base.txt")  # back to HEAD's content
        self.old(tree)
        self.assert_kept(tree, "staged content")
        write(os.path.join(tree, "base.txt"), "third\n")
        self.old(tree)
        self.assert_kept(tree, "staged content")
        git(tree, "reset", "-q")
        write(os.path.join(tree, "gone.txt"), "only staged\n")
        git(tree, "add", "gone.txt")
        os.remove(os.path.join(tree, "gone.txt"))
        self.old(tree)
        self.assert_kept(tree, "staged content")

    def test_unmerged_files_keep(self):
        tree = self.agent()
        write(os.path.join(tree, "base.txt"), "mine\n")
        git(tree, "stash", "-q")
        write(os.path.join(tree, "base.txt"), "theirs\n")
        git(tree, "commit", "-q", "-am", "theirs")
        subprocess.run(["git", "-C", tree, "stash", "pop", "-q"], capture_output=True)
        self.old(tree)
        self.assert_kept(tree, "unmerged")

    # The check just before the removal.

    def during_rescue(self, change, *texts, head_only=False):
        tree = self.agent(branch=not head_only)
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        real = worktree_sweep.rescue

        def rescue_then_change(wt, *args, **kw):
            result = real(wt, *args, **kw)
            change(tree)
            return result

        with mock.patch.object(worktree_sweep, "rescue", rescue_then_change):
            out = self.assert_kept(tree, "changed while", "rescue/agent-a1", *texts)
        self.assertEqual(self.show("rescue/agent-a1:new.txt"), "draft\n")
        return tree, out

    def test_file_changed_during_the_rescue_keeps(self):
        self.during_rescue(lambda t: write(os.path.join(t, "new.txt"), "newer\n"))

    def test_new_file_during_the_rescue_keeps(self):
        self.during_rescue(lambda t: write(os.path.join(t, "late.txt"), "x\n"))

    def test_commit_during_the_rescue_keeps(self):
        self.during_rescue(lambda t: git(t, "commit", "-q", "--allow-empty", "-m", "late"))

    def test_lock_during_the_rescue_keeps(self):
        tree, _ = self.during_rescue(lambda t: self.lock(t, "claude agent late"))
        self.assertEqual(self.lock_reason(tree), "claude agent late")

    def test_rescue_branch_lost_before_the_removal_keeps(self):
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        real = worktree_sweep.rescue

        def rescue_then_drop(wt, *args, **kw):
            result = real(wt, *args, **kw)
            git(self.main, "branch", "-q", "-D", result[0])
            return result

        with mock.patch.object(worktree_sweep, "rescue", rescue_then_drop):
            self.assert_kept(tree, "changed while")

    def test_process_arriving_before_the_removal_keeps(self):
        for late in (lambda tree: [tree], lambda tree: None):
            tree = self.agent(f"agent-{'b' if late('x') else 'c'}")
            self.old(tree)
            with mock.patch.object(worktree_sweep, "busy_dirs", side_effect=[[], late(tree)]):
                self.assert_kept(tree, "changed while")
            git(self.main, "worktree", "remove", tree)

    def test_failed_removal_puts_the_lock_back(self):
        tree = self.agent()
        self.old(tree)
        reason = "claude agent agent-a1"
        self.lock(tree, reason)
        self.wrap_git('*"worktree remove"*) exit 1 ;;')
        self.assert_kept(tree, "refused")
        self.assertEqual(self.lock_reason(tree), reason)

    # The budget never stops a removal.

    def wrap_git(self, case):
        """Put a `git` first on PATH that does `case` and then runs the real git."""
        real = shutil.which("git", path=os.environ["PATH"].split(os.pathsep, 1)[1])
        path = os.path.join(self.bin, "git")
        with open(path, "w") as f:
            f.write(f'#!/bin/sh\ncase "$*" in {case} esac\nexec "{real}" "$@"\n')
        os.chmod(path, 0o755)

    def test_slow_removal_outlasts_the_budget(self):
        first, second = self.agent("agent-a1"), self.agent("agent-a2")
        for tree in (first, second):
            self.old(tree)
            self.lock(tree, "claude agent x")
        self.wrap_git('*"worktree remove"*) sleep 6 ;;')
        out = self.stale("--apply", "--budget", "5", code=5)
        self.assertEqual([os.path.exists(first), os.path.exists(second)].count(False), 1, out)
        self.assertIn("removed 1, rescued 0", out)
        self.assertIn("budget", out)

    def test_slow_unlock_is_followed_by_the_removal(self):
        tree = self.agent()
        self.old(tree)
        self.lock(tree, "claude agent x")
        self.wrap_git('*"worktree unlock"*) sleep 6 ;;')
        self.stale("--apply", "--budget", "5")
        self.assertFalse(os.path.exists(tree))

    def test_slow_removal_outlasts_the_budget_in_done_mode(self):
        tree = self.agent()
        self.wrap_git('*"worktree remove"*) sleep 6 ;;')
        self.run_sweep("--apply", "--budget", "5", "--done", tree)
        self.assertFalse(os.path.exists(tree))


class StaleReviewTest(StaleFixture):
    """Findings of the independent review."""

    wrap_git = StaleTest.wrap_git

    # 1. A rescue never takes more than what was judged.

    def emptied_path(self):
        self.ignore(".env", "node_modules/", "*.log")
        write(os.path.join(self.main, ".env"), "A=1\n")
        tree = self.agent()
        os.remove(os.path.join(tree, "base.txt"))
        os.mkdir(os.path.join(tree, "base.txt"))
        write(os.path.join(tree, ".env"), "A=1\n")
        self.touch(tree, "node_modules/a.js", "r.log")
        self.old(tree)
        return tree

    def test_file_turned_empty_folder_rescues_no_ignored_file(self):
        tree = self.emptied_path()
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertEqual(self.files_of("rescue/agent-a1"), [])

    def test_rescue_commit_with_an_unmeant_path_keeps_the_tree(self):
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        real = worktree_sweep.rescue_commit

        def with_extra(path, head, rels):
            write(os.path.join(path, "extra.txt"), "x")
            commit = real(path, head, [*rels, "extra.txt"])
            os.remove(os.path.join(path, "extra.txt"))
            return commit

        with mock.patch.object(worktree_sweep, "rescue_commit", with_extra):
            self.assert_kept(tree, "rescue failed", "extra.txt")
        self.assertFalse(self.exists("rescue/agent-a1"))

    # 2. Changes made while the last walk ran.

    def during_second_walk(self, tree, change):
        real, calls = worktree_sweep.nested_repo, []

        def walk(path):
            result = real(path)
            calls.append(path)
            if len(calls) == 2:
                change()
            return result

        with mock.patch.object(worktree_sweep, "nested_repo", walk):
            self.assert_kept(tree, "changed while")
        self.assertEqual(len(calls), 2)

    def test_new_file_in_a_dirty_tree_during_the_walk_keeps(self):
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        self.during_second_walk(tree, lambda: write(os.path.join(tree, "late.txt"), "late"))

    def test_new_ignored_env_in_a_clean_tree_during_the_walk_keeps(self):
        self.ignore(".env")
        tree = self.agent()
        self.old(tree)
        self.during_second_walk(tree, lambda: write(os.path.join(tree, ".env"), "A=1\n"))

    def test_checkout_and_commit_during_the_walk_keeps(self):
        tree = self.agent()
        self.old(tree)

        def change():
            git(tree, "checkout", "-q", "--detach")
            git(tree, "commit", "-q", "--allow-empty", "-m", "late")

        self.during_second_walk(tree, change)

    # 3. A submodule folder that was never initialized.

    def submodule_tree(self):
        lib = os.path.join(self.tmp, "lib")
        subprocess.run(["git", "init", "-q", "-b", "main", lib], check=True)
        git(lib, "config", "user.email", "t@example.com")
        git(lib, "config", "user.name", "T")
        self.commit(lib, "lib.txt")
        git(self.main, "-c", "protocol.file.allow=always", "submodule", "add", "-q", lib, "lib")
        git(self.main, "commit", "-q", "-m", "lib")
        git(self.main, "push", "-q", "origin", "main")
        tree = self.agent()
        self.old(tree)
        return tree

    def test_files_in_an_uninitialized_submodule_folder_keep(self):
        tree = self.submodule_tree()
        write(os.path.join(tree, "lib", "notes.txt"), "mine\n")
        self.old(tree)
        self.assertEqual(out_of(tree, "--no-optional-locks", "status", "--porcelain", "--ignored"), "")
        self.assert_kept(tree, "submodule folder is not empty: lib")

    def test_empty_uninitialized_submodule_folder_does_not_keep(self):
        tree = self.submodule_tree()
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)

    def assert_submodule_change_kept(self, tree):
        self.old(tree)
        self.assert_kept(tree, "a submodule entry was changed: lib")
        self.assertFalse(self.exists("rescue/agent-a1"))

    def bump(self, tree):
        git(tree, "update-index", "--cacheinfo", f"160000,{'1' * 40},lib")

    def test_staged_submodule_pointer_keeps(self):
        tree = self.submodule_tree()
        self.bump(tree)
        self.assert_submodule_change_kept(tree)

    def test_pointer_bump_left_staged_by_a_soft_reset_keeps(self):
        tree = self.submodule_tree()
        self.bump(tree)
        git(tree, "commit", "-q", "-m", "bump")
        git(tree, "reset", "-q", "--soft", "HEAD~1")
        self.assert_submodule_change_kept(tree)

    def test_submodule_entry_removed_from_the_index_keeps(self):
        tree = self.submodule_tree()
        git(tree, "rm", "-q", "--cached", "lib")
        self.assert_submodule_change_kept(tree)

    def test_deleted_submodule_folder_keeps(self):
        tree = self.submodule_tree()
        os.rmdir(os.path.join(tree, "lib"))
        self.assert_submodule_change_kept(tree)

    def test_staged_pointer_that_status_is_told_to_ignore_keeps(self):
        tree = self.submodule_tree()
        git(self.main, "config", "submodule.lib.ignore", "all")
        git(self.main, "config", "diff.ignoreSubmodules", "all")
        self.bump(tree)
        self.assert_submodule_change_kept(tree)

    def test_deleted_submodule_folder_that_status_is_told_to_ignore_keeps(self):
        tree = self.submodule_tree()
        git(self.main, "config", "diff.ignoreSubmodules", "all")
        os.rmdir(os.path.join(tree, "lib"))
        self.assert_submodule_change_kept(tree)

    # 4. A removal that fails.

    def read_only_junk(self, tree):
        folder = os.path.join(tree, "node_modules", "pkg")
        self.touch(tree, "node_modules/pkg/i.js")
        self.old(tree)
        os.chmod(folder, 0o555)
        self.addCleanup(lambda: os.path.isdir(folder) and os.chmod(folder, 0o755))

    def test_partly_removed_tree_is_reported_with_the_branch(self):
        self.ignore("node_modules/")
        for name, dirty, holder in (("agent-a1", True, "rescue/agent-a1"), ("agent-a2", False, "worktree-agent-a2")):
            tree = self.agent(name)
            if dirty:
                write(os.path.join(tree, "new.txt"), "draft\n")
            self.read_only_junk(tree)
            self.lock(tree, "claude agent x")
            out = self.apply()
            self.assertNotIn(tree, out_of(self.main, "worktree", "list"))
            self.assertIn(f"partly removed; folder left at {tree}", out)
            self.assertIn(holder, out)
            self.assertNotIn("kept as it was", out)

    def test_partly_removed_detached_tree_names_a_branch_with_its_head(self):
        self.ignore("node_modules/")
        tree = self.agent(branch=False)
        self.read_only_junk(tree)
        out = self.apply()
        self.assertIn("work is on refs/", out)

    def test_failed_relock_is_reported(self):
        tree = self.agent()
        self.old(tree)
        self.lock(tree, "claude agent x")
        self.wrap_git('*"worktree remove"*|*"worktree lock"*) exit 1 ;;')
        self.assert_kept(tree, "refused", "lock could not be put back")

    # 5. .env and database names in any part of the path.

    def test_untracked_file_in_an_env_folder(self):
        tree = self.agent()
        write(os.path.join(tree, ".env.d", "secret"), "s\n")
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        self.assert_kept(tree, "differs from the main checkout: .env.d/secret")
        self.assertFalse(self.exists("rescue/agent-a1"))
        write(os.path.join(self.main, ".env.d", "secret"), "s\n")
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)
        self.assertEqual(self.files_of("rescue/agent-a1"), ["base.txt", "new.txt"])

    # 6. A time that cannot be read.

    def test_unreadable_creation_time_keeps(self):
        tree = self.agent()
        self.old(tree)
        real = os.stat

        def stat(path, *args, **kw):
            if str(path).endswith("commondir"):
                raise PermissionError(13, "no", path)
            return real(path, *args, **kw)

        with mock.patch.object(worktree_sweep.os, "stat", stat):
            self.assert_kept(tree, "cannot tell when")

    def test_unreadable_reflog_keeps(self):
        tree = self.agent()
        self.old(tree)
        log = os.path.join(self.gitdir(tree), "logs", "HEAD")
        os.chmod(log, 0)
        self.addCleanup(lambda: os.path.exists(log) and os.chmod(log, 0o644))
        self.assert_kept(tree, "cannot tell when")
        os.chmod(log, 0o644)
        write(log, "garbage\n")
        self.assert_kept(tree, "cannot tell when")

    def test_empty_reflog_does_not_keep_for_ever(self):
        tree = self.agent()
        self.old(tree)
        write(os.path.join(self.gitdir(tree), "logs", "HEAD"), "")  # as `git reflog expire` leaves it
        out = self.apply()
        self.assertFalse(os.path.exists(tree), out)

    # 7. A repo that tells git to trust less.

    def test_same_size_edit_with_a_restored_mtime_is_seen(self):
        git(self.main, "config", "core.trustctime", "false")
        git(self.main, "config", "core.checkStat", "minimal")
        tree = self.agent()
        self.old(tree)
        git(tree, "status")  # the index now records the old mtime
        file = os.path.join(tree, "base.txt")
        before = os.stat(file)
        time.sleep(1.1)
        write(file, "BASE.TXT")
        os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
        out = self.apply()
        self.assertEqual(self.show("rescue/agent-a1:base.txt"), "BASE.TXT", out)

    # 8. A git failure says which command and why.

    def test_git_failure_names_the_command_and_the_error(self):
        tree = self.agent()
        write(os.path.join(tree, "new.txt"), "draft\n")
        self.old(tree)
        self.wrap_git("""*" add -A "*) echo 'no room' >&2; echo 'left' >&2; exit 1 ;;""")
        self.assert_kept(tree, "git add failed: no room left")


if __name__ == "__main__":
    unittest.main()
