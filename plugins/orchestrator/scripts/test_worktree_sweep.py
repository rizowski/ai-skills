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

    def refs(self):
        return subprocess.run(["git", "-C", self.main, "for-each-ref", "--format=%(refname)"],
                              check=True, capture_output=True, text=True).stdout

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


    # Helpers for the safety tests.

    def age(self, root, days):
        """Set the mtime of every file, link and folder under root to DAYS days ago (links not followed)."""
        old = time.time() - days * 86400
        for dirpath, dirnames, filenames in os.walk(root):
            for n in filenames + dirnames:
                os.utime(os.path.join(dirpath, n), (old, old), follow_symlinks=False)
            os.utime(dirpath, (old, old))

    def run_sweep(self, *args):
        """(exit code, stdout) without asserting the code."""
        self.set_prs()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = worktree_sweep.main_cli(["--repo", self.main, "--no-fetch", *args])
        return code, out.getvalue()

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

    def lock(self, path, reason):
        git(self.main, "worktree", "lock", "--reason", reason, path)

    def lock_reason(self, path):
        trees = worktree_sweep.list_worktrees(self.main)
        return next(w["locked"] for w in trees if os.path.realpath(w["path"]) == os.path.realpath(path))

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

    def symbolic_head(self, path):
        return subprocess.run(["git", "-C", path, "symbolic-ref", "-q", "HEAD"],
                              capture_output=True, text=True).stdout.strip()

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


if __name__ == "__main__":
    unittest.main()
