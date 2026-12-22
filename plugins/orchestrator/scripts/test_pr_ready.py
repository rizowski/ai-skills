"""Tests for pr_ready.py. Run with `python3 -m unittest` in this folder.

review_covers and the fetches use real git repos in temp folders. gh is stubbed: no test
calls the network.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import orch_state  # noqa: E402
import pr_ready  # noqa: E402
from ledger import Ledger  # noqa: E402
from pr_ready import blocker, promote, refresh, review_covers  # noqa: E402

SHA = "a" * 40
PR = {"number": 12, "state": "OPEN", "draft": True, "mergeable": "MERGEABLE", "checks": "SUCCESS", "sha": SHA}
REC = {"reviewed": SHA}
IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(folder, *args):
    p = subprocess.run(["git", "-C", folder, *args], check=True, capture_output=True, text=True,
                       env={**os.environ, **IDENTITY})
    return p.stdout.strip()


def write(folder, path, text):
    full = os.path.join(folder, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb" if isinstance(text, bytes) else "w") as f:
        f.write(text)


def commit(folder, files, message="c"):
    for path, text in files.items():
        write(folder, path, text)
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", message)
    return git(folder, "rev-parse", "HEAD")


def lines(count, word="x"):
    return "".join("%s%d\n" % (word, i) for i in range(count))


class Temp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        env = mock.patch.dict(os.environ, {**IDENTITY, "ORCHESTRATOR_STATE_DIR": os.path.join(self.root, "state")})
        env.start()
        self.addCleanup(env.stop)


class Blocker(unittest.TestCase):
    def test_order_and_words(self):
        bad = {**PR, "mergeable": "CONFLICTING", "checks": "FAILURE"}
        rec = {"reviewed": SHA, "held_by": 476}
        self.assertEqual(blocker(bad, rec, set(), {476}, False), "conflict")
        self.assertEqual(blocker({**bad, "mergeable": "MERGEABLE"}, rec, set(), {476}, False), "checks failing")
        self.assertEqual(blocker({**PR, "checks": "ERROR"}, rec, set(), {476}, False), "checks failing")
        self.assertEqual(blocker({**PR, "checks": "PENDING"}, rec, set(), {476}, False), "needs review")
        self.assertEqual(blocker({**PR, "checks": "PENDING"}, rec, set(), {476}, True), "held by #476")
        self.assertEqual(blocker({**PR, "checks": "PENDING"}, {"reviewed": SHA, "held_by": "Q-3"}, {"Q-3"}, set(), True),
                         "held by question Q-3")
        self.assertEqual(blocker({**PR, "checks": "PENDING"}, REC, set(), set(), True), "checks running")
        self.assertEqual(blocker(PR, REC, set(), set(), True), "ready")

    def test_hold_clears_when_the_other_pr_merges(self):
        rec = {"reviewed": SHA, "held_by": 476}
        self.assertEqual(blocker(PR, rec, set(), {476, 477}, True), "held by #476")
        self.assertEqual(blocker(PR, rec, set(), {477}, True), "ready")

    def test_never_promotes_without_a_recorded_review(self):
        self.assertEqual(blocker(PR, {}, set(), set(), False), "needs review")
        self.assertEqual(blocker(PR, {}, set(), set(), True), "needs review")

    def test_unknown_mergeable_is_not_ready(self):
        self.assertEqual(blocker({**PR, "mergeable": "UNKNOWN"}, REC, set(), set(), True), "checks running")

    def test_no_checks_pass_and_an_unknown_state_does_not(self):
        self.assertEqual(blocker({**PR, "checks": "NONE"}, REC, set(), set(), True), "ready")
        self.assertEqual(blocker({**PR, "checks": "EXPECTED"}, REC, set(), set(), True), "checks running")


class Covers(Temp):
    """main has one commit; branch `f` holds the reviewed commit."""

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.root, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        commit(self.repo, {"app.py": lines(10), "drizzle/x": "1\n",
                           ".gitattributes": "drizzle/meta/*.json linguist-generated=true\nbig.gen linguist-generated\n"})
        self.publish()
        git(self.repo, "switch", "-qc", "f")
        self.reviewed = commit(self.repo, {"feature.py": lines(20)})

    def publish(self):
        git(self.repo, "update-ref", "refs/remotes/origin/main", "main")

    def on_main(self, files, message="c"):
        git(self.repo, "switch", "-q", "main")
        commit(self.repo, files, message)
        self.publish()
        git(self.repo, "switch", "-q", "f")

    def covers(self, head, reviewed=None):
        return review_covers(self.repo, reviewed or self.reviewed, head, "main")

    def test_same_commit(self):
        self.assertTrue(self.covers(self.reviewed))

    def test_merging_main_keeps_the_review(self):
        self.on_main({"other.py": lines(500)})
        git(self.repo, "merge", "-q", "--no-edit", "main")
        self.assertTrue(self.covers(git(self.repo, "rev-parse", "HEAD")))

    def test_code_written_inside_a_merge_commit_counts(self):
        self.on_main({"other.py": lines(5)})
        git(self.repo, "merge", "-q", "--no-commit", "main")
        self.assertFalse(self.covers(commit(self.repo, {"slipped.py": lines(150)}, "merge")))

    def test_a_resolved_conflict_is_counted(self):
        self.on_main({"feature.py": lines(3, "m")})
        for size, covered in ((10, True), (200, False)):
            git(self.repo, "reset", "-q", "--hard", self.reviewed)
            with self.assertRaises(subprocess.CalledProcessError):
                git(self.repo, "merge", "-q", "--no-commit", "main")
            self.assertEqual(self.covers(commit(self.repo, {"feature.py": lines(size, "r")})), covered, size)

    def test_snapshot_does_not_count(self):
        self.assertTrue(self.covers(commit(self.repo, {"db/0115_snapshot.json": lines(6209)})))

    def test_other_skipped_files_do_not_count(self):
        names = ["README.md", "uv.lock", "package-lock.json", "pnpm-lock.yaml", "a.snap",
                 "drizzle/meta/journal.json", "big.gen"]
        self.assertTrue(self.covers(commit(self.repo, {n: lines(200) for n in names})))

    def test_a_name_that_only_ends_in_lock_counts(self):
        self.assertFalse(self.covers(commit(self.repo, {"clock.json": lines(200)})))
        self.assertFalse(self.covers(commit(self.repo, {"src/block.yaml": lines(200)})))

    def test_a_branch_cannot_hide_a_dropped_change_of_main_in_a_merge(self):
        self.on_main({"app.py": lines(300, "m")})
        head = commit(self.repo, {".gitattributes": "*.py -merge\n", "app.py": lines(9)})
        self.assertTrue(self.covers(head))
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.repo, "merge", "-q", "--no-commit", "main")
        git(self.repo, "checkout", "-q", "--ours", "app.py")
        self.assertFalse(self.covers(commit(self.repo, {}, "merge")))

    def test_the_review_of_a_squash_merged_pr_does_not_cover_later_commits(self):
        head = commit(self.repo, {"small.py": "1\n"})
        self.on_main({"feature.py": lines(20)}, "squash")
        self.assertIs(self.covers(head), False)
        self.on_main({"other.py": lines(5)})
        self.assertIs(self.covers(head), False)

    def test_a_conflict_that_keeps_the_file_of_main_is_not_on_the_base(self):
        git(self.repo, "switch", "-q", "main")
        start = commit(self.repo, {".gitattributes": "*.dat -merge\n", "a.dat": "1\n", "b.bin": b"\x00\x01"})
        for name, mine, theirs in (("a.dat", "2\n", "3\n"), ("b.bin", b"\x00\x02", b"\x00\x03")):
            git(self.repo, "switch", "-q", "main")
            git(self.repo, "reset", "-q", "--hard", start)
            self.publish()
            git(self.repo, "switch", "-qC", "f")
            reviewed = commit(self.repo, {name: mine})
            head = commit(self.repo, {"small.py": "1\n"})
            self.assertTrue(self.covers(head, reviewed), name)
            self.on_main({name: theirs}, "other change")
            self.assertTrue(self.covers(head, reviewed), name)
            self.on_main({name: mine}, "squash")
            self.assertIs(self.covers(head, reviewed), False, name)

    def test_a_failed_squash_check_is_unknown(self):
        head, real = commit(self.repo, {"small.py": "1\n"}), subprocess.run

        def broken(cmd, *a, **kw):
            if "merge-tree" in cmd:
                return subprocess.CompletedProcess(cmd, code, b"", b"boom")
            return real(cmd, *a, **kw)
        self.assertTrue(self.covers(head))
        for code in (128, 1):  # git exits 1 without output for a missing commit
            with mock.patch.object(pr_ready.subprocess, "run", broken):
                self.assertIsNone(self.covers(head), code)

    def test_a_branch_cannot_mark_its_own_files_generated(self):
        head = commit(self.repo, {".gitattributes": "*.py linguist-generated=true\n", "more.py": lines(200)})
        self.assertFalse(self.covers(head))

    def test_150_code_lines_need_a_review(self):
        plus_149 = commit(self.repo, {"more.py": lines(149)})
        self.assertTrue(self.covers(plus_149))
        self.assertFalse(self.covers(commit(self.repo, {"one.py": "1\n"})))

    def test_works_from_a_subfolder(self):
        head = commit(self.repo, {"drizzle/meta/j.json": lines(200)})
        self.assertTrue(review_covers(os.path.join(self.repo, "drizzle"), self.reviewed, head, "main"))

    def test_a_new_binary_file_needs_a_review(self):
        self.assertFalse(self.covers(commit(self.repo, {"tool.bin": b"\x00\x01\x02"})))

    def test_clean_rebase_keeps_the_review(self):
        self.on_main({"other.py": lines(500)})
        git(self.repo, "rebase", "-q", "main")
        self.assertTrue(self.covers(git(self.repo, "rev-parse", "HEAD")))

    def test_rebase_with_a_changed_diff_needs_a_review(self):
        self.on_main({"other.py": lines(5)})
        git(self.repo, "rebase", "-q", "main")
        self.assertFalse(self.covers(commit(self.repo, {"feature.py": lines(21)})))
        git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        write(self.repo, "feature.py", lines(20).replace("x3\n", "    x3\n"))
        git(self.repo, "commit", "-qa", "--amend", "--no-edit")
        self.assertFalse(self.covers(git(self.repo, "rev-parse", "HEAD")))

    def test_a_base_commit_is_not_a_review(self):
        self.on_main({"other.py": lines(5)})
        tip = git(self.repo, "rev-parse", "main")
        git(self.repo, "merge", "-q", "--no-edit", "main")
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertFalse(self.covers(head, reviewed=tip))
        self.assertFalse(self.covers(head, reviewed=git(self.repo, "rev-parse", "main~1")))
        self.on_main({"more.py": "1\n"})
        git(self.repo, "switch", "-q", "main")
        git(self.repo, "merge", "-q", "--no-edit", "f")  # the branch is now part of the base
        self.publish()
        self.assertFalse(self.covers(head))

    def test_color_settings_do_not_change_the_answer(self):
        for key in ("color.ui", "color.diff"):
            git(self.repo, "config", key, "always")
        self.on_main({"other.py": lines(500)})
        git(self.repo, "rebase", "-q", "main")
        rebased = git(self.repo, "rev-parse", "HEAD")
        self.assertTrue(self.covers(rebased))
        self.assertTrue(self.covers(commit(self.repo, {"small.py": "1\n"}), reviewed=rebased))

    def test_git_failure_is_not_covered(self):
        self.assertFalse(self.covers("b" * 40))
        self.assertFalse(review_covers(self.repo, self.reviewed, commit(self.repo, {"a": "1\n"}), "nope"))
        self.assertFalse(review_covers(os.path.join(self.root, "gone"), self.reviewed, "b" * 40, "main"))
        with mock.patch.object(pr_ready.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertFalse(self.covers("b" * 40))

    def test_a_failed_first_read_is_unknown(self):
        head = commit(self.repo, {"a": "1\n"})
        self.assertIsNone(review_covers(self.repo, self.reviewed, head, "nope"))
        self.assertIsNone(self.covers(head, reviewed="b" * 40))


def node(number, draft=True, state="OPEN", mergeable="MERGEABLE", checks="SUCCESS", sha=SHA, base_sha=None,
         labels=("step: code review", "bug")):
    return {"number": number, "title": "PR %d" % number, "url": "https://github.com/acme/widgets/pull/%d" % number,
            "state": state, "isDraft": draft, "mergeable": mergeable, "reviewDecision": None, "headRefOid": sha,
            "baseRefName": "main", "baseRefOid": base_sha, "labels": {"nodes": [{"name": n} for n in labels]},
            "comments": {"totalCount": 0}, "reviews": {"totalCount": 0}, "reviewThreads": {"nodes": []},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": None if checks == "NONE" else {"state": checks}}}]}}


class Gh:
    """A stand-in for orch_state.gh. `prs` is GitHub; `fail` names what exits 1."""

    def __init__(self, *nodes):
        self.prs = {n["number"]: n for n in nodes}
        self.fail = set()
        self.others = set()
        self.during = {}  # "number", "ready" or "edit": runs while that call is in flight
        self.calls = []

    def __call__(self, args, timeout=30):
        self.calls.append(list(args))
        if args[:2] == ["repo", "view"]:
            return "acme/widgets\n"
        if args[:2] == ["api", "graphql"]:
            query = next(a for a in args if a.startswith("query="))
            if "search(" in query:
                if "search" in self.fail:
                    raise RuntimeError("search boom")
                return json.dumps({"data": {"search": {"nodes": [n for n in self.prs.values()
                                                           if n["state"] == "OPEN" and n["number"] not in self.others]}}})
            number = int(query.split("pullRequest(number: ")[1].split(")")[0])
            self.during.get("number", lambda: None)()
            if "number" in self.fail or number not in self.prs:
                raise RuntimeError("number boom")
            return json.dumps({"data": {"repository": {"p%d" % number: self.prs[number]}}})
        name = "undo" if "--undo" in args else args[1]
        if name in ("ready", "edit"):
            self.during.get(name, lambda: None)()
        if name in self.fail:
            raise RuntimeError("%s boom" % name)
        return ""

    def writes(self):
        return [c for c in self.calls if c[0] == "pr"]


class Stubbed(Temp):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.root, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        self.led = Ledger(self.repo)
        self.gh = Gh(node(12))
        patcher = mock.patch.object(orch_state, "gh", self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def seen(self, head=SHA):
        """As if refresh first saw this head long ago."""
        self.led.set_pr(12, head=head, head_since=0)

    def rows(self, now=1000):
        return {r["number"]: r for r in refresh(self.repo, "acme/widgets", now)}

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pr_ready.main(list(args))
        self.err = err.getvalue()
        return code, out.getvalue()

    def chdir(self):
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def quietly(self, fn, *args):
        self.err = io.StringIO()
        with contextlib.redirect_stderr(self.err):
            return fn(*args)


class Refresh(Stubbed):
    def test_row_has_the_blocker_and_its_age(self):
        row = self.rows(1000)[12]
        self.assertEqual({k: row[k] for k in ("number", "title", "url", "blocker", "since", "risk", "draft")},
                         {"number": 12, "title": "PR 12", "url": "https://github.com/acme/widgets/pull/12",
                          "blocker": "needs review", "since": 1000, "risk": None, "draft": True})
        self.assertEqual(self.rows(2000)[12]["since"], 1000)
        self.led.set_pr(12, reviewed=SHA, risk="drops a column")
        row = self.rows(3000)[12]
        self.assertEqual((row["blocker"], row["since"], row["risk"]), ("ready", 3000, "drops a column"))
        self.assertEqual(self.led.pr(12)["blocker"], "ready")
        self.assertEqual(self.gh.writes(), [])

    def test_ready_needs_the_same_head_for_120_seconds(self):
        for checks in ("SUCCESS", "NONE"):
            self.led.set_pr(12, reviewed=SHA, head=None, blocker=None)
            self.gh.prs[12] = node(12, checks=checks)
            self.assertEqual(self.rows(1000)[12]["blocker"], "checks running", checks)
            self.assertEqual(self.rows(1119)[12]["blocker"], "checks running", checks)
            self.assertEqual(self.rows(1120)[12]["blocker"], "ready", checks)

    def test_a_new_head_restarts_the_wait(self):
        self.led.set_pr(12, reviewed=SHA)
        self.rows(1000)
        self.assertEqual(self.rows(1120)[12]["blocker"], "ready")
        self.gh.prs[12] = node(12, sha="b" * 40)
        self.led.set_pr(12, reviewed="b" * 40)
        self.assertEqual(self.rows(1121)[12]["blocker"], "checks running")
        self.assertEqual(self.rows(1240)[12]["blocker"], "checks running")
        self.assertEqual(self.rows(1241)[12]["blocker"], "ready")

    def test_hold_on_a_pr_clears_only_when_it_is_known_done(self):
        self.led.set_pr(12, reviewed=SHA, held_by=476)
        self.seen()
        self.assertEqual(self.rows()[12]["blocker"], "held by #476")  # the fetch by number fails
        self.gh.prs[476] = node(476)
        self.gh.fail.add("number")
        self.assertEqual(self.rows()[12]["blocker"], "held by #476")
        self.gh.fail.clear()
        self.gh.prs[476] = node(476, state="MERGED")
        self.assertEqual(self.rows()[12]["blocker"], "ready")
        self.gh.fail.add("number")
        self.assertEqual(self.rows()[12]["blocker"], "ready")

    def test_a_hold_set_while_the_old_one_is_read_is_kept(self):
        self.led.set_pr(12, reviewed=SHA, held_by=476)
        self.seen()
        self.gh.prs[476] = node(476, state="MERGED")
        self.gh.during["number"] = lambda: self.led.set_pr(12, held_by="Q-9")
        row = self.rows()[12]
        self.assertEqual((row["blocker"], row["held_by"]), ("held by question Q-9", "Q-9"))
        self.assertEqual(self.led.pr(12)["held_by"], "Q-9")

    def test_a_review_cleared_while_the_hold_is_read_counts(self):
        self.led.set_pr(12, reviewed=SHA, held_by=476)
        self.seen()
        self.gh.prs[476] = node(476, state="MERGED")
        self.gh.during["number"] = lambda: self.led.set_pr(12, reviewed=None)
        self.assertEqual(self.rows()[12]["blocker"], "needs review")

    def test_unknown_mergeable_keeps_the_last_known_blocker(self):
        for mergeable, now in (("CONFLICTING", 1000), ("UNKNOWN", 2000), ("CONFLICTING", 3000)):
            self.gh.prs[12] = node(12, mergeable=mergeable)
            row = self.rows(now)[12]
            self.assertEqual((row["blocker"], row["since"]), ("conflict", 1000), mergeable)
        self.gh.prs[12] = node(12, mergeable="UNKNOWN", sha="b" * 40)  # a new head: nothing is known
        self.assertEqual(self.rows(4000)[12]["blocker"], "needs review")

    def test_unknown_mergeable_never_makes_a_pr_ready(self):
        self.led.set_pr(12, reviewed=SHA)
        self.seen()
        self.assertEqual(self.rows()[12]["blocker"], "ready")
        self.gh.prs[12] = node(12, mergeable="UNKNOWN")
        self.assertEqual(self.rows()[12]["blocker"], "checks running")

    def test_hold_on_another_authors_open_pr_stays(self):
        self.led.set_pr(12, reviewed=SHA, held_by=476)
        self.gh.prs[476] = node(476)
        self.gh.others.add(476)  # not in the user's search, only found by number
        rows = self.rows()
        self.assertEqual((sorted(rows), rows[12]["blocker"]), ([12], "held by #476"))
        self.assertEqual(self.led.pr(12)["held_by"], 476)

    def test_hold_on_a_question_clears_when_it_is_answered(self):
        q = self.led.add("question", "Ship it?")["id"]
        self.led.set_pr(12, reviewed=SHA, held_by=q)
        self.seen()
        self.assertEqual(self.rows()[12]["blocker"], "held by question %s" % q)
        self.led.resolve(q, "working")
        self.assertEqual(self.rows()[12]["blocker"], "held by question %s" % q)
        self.led.resolve(q, "answered", answer="yes")
        self.assertEqual(self.rows()[12]["blocker"], "ready")
        self.led.set_pr(12, held_by="Q-99")
        self.assertEqual(self.rows()[12]["blocker"], "held by question Q-99")

    def test_gh_failure_raises(self):
        self.gh.fail.add("search")
        with self.assertRaises(RuntimeError):
            self.rows()


class Remote(Stubbed):
    """`origin` is a bare repo; the PR head and the new main commits exist only there."""

    def setUp(self):
        super().setUp()
        self.origin = os.path.join(self.root, "origin.git")
        git(self.root, "init", "-q", "--bare", "-b", "main", self.origin)
        git(self.repo, "remote", "add", "origin", self.origin)
        commit(self.repo, {"app.py": lines(10)})
        git(self.repo, "push", "-q", "origin", "main")
        other = self.other = os.path.join(self.root, "other")
        git(self.root, "clone", "-q", self.origin, other)
        git(other, "switch", "-qc", "f")
        self.reviewed = commit(other, {"feature.py": lines(20)})
        git(other, "push", "-q", "origin", "f")
        git(self.repo, "fetch", "-q", "origin", "f")
        git(other, "switch", "-q", "main")
        self.base_sha = commit(other, {"main.py": lines(500)})
        git(other, "push", "-q", "origin", "main")
        git(other, "switch", "-q", "f")
        git(other, "merge", "-q", "--no-edit", "main")
        self.head = git(other, "rev-parse", "HEAD")
        git(other, "push", "-q", "origin", "HEAD:refs/pull/12/head")
        self.gh.prs[12] = node(12, sha=self.head, base_sha=self.base_sha)
        self.led.set_pr(12, reviewed=self.reviewed)
        self.seen(self.head)

class Fetching(Remote):
    def state(self):
        return [git(self.repo, *a) for a in (["rev-parse", "HEAD"], ["for-each-ref", "refs/heads"],
                                             ["status", "--porcelain"])]

    def git_calls(self):
        calls, real = [], subprocess.run

        def spy(cmd, *a, **kw):
            calls.append(cmd)
            return real(cmd, *a, **kw)
        with mock.patch.object(pr_ready.subprocess, "run", spy):
            rows = self.rows()
        return rows[12]["blocker"], [c for c in calls if "fetch" in c]

    def test_missing_head_and_base_are_fetched_once(self):
        before = self.state()
        got, fetches = self.git_calls()
        self.assertEqual((got, len(fetches)), ("ready", 2))
        self.assertEqual(git(self.repo, "rev-parse", "origin/main"), self.base_sha)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.git_calls(), ("ready", []))

    def test_no_fetch_without_a_recorded_review(self):
        self.led.set_pr(12, reviewed=None)
        self.assertEqual(self.git_calls(), ("needs review", []))

    def test_network_failure_is_not_covered(self):
        git(self.repo, "remote", "set-url", "origin", os.path.join(self.root, "nowhere"))
        self.assertEqual(self.rows()[12]["blocker"], "needs review")


class Reviewed(Remote):
    """The PR's commits: `reviewed`, then `head`, a merge of the main tip `base_sha`."""

    def setUp(self):
        super().setUp()
        self.led.set_pr(12, reviewed=None)
        self.chdir()

    def record(self, sha):
        return self.run_cli("reviewed", "12", "--head", sha)[0]

    def test_the_head_is_fetched_when_missing(self):
        git(self.repo, "fetch", "-q", "origin", "main")
        self.assertEqual(self.record(self.head), 0)
        self.assertEqual(self.led.pr(12)["reviewed"], self.head)

    def test_an_own_commit_of_the_pr_is_taken(self):
        self.assertEqual(self.record(self.reviewed[:10]), 0)
        self.assertEqual(self.led.pr(12)["reviewed"], self.reviewed)

    def test_a_base_commit_is_refused(self):
        self.assertEqual(self.record(self.base_sha), 2)
        self.assertIn("#12", self.err)
        self.assertEqual(self.led.pr(12).get("reviewed"), None)

    def test_a_commit_that_is_not_in_the_pr_is_refused(self):
        git(self.repo, "switch", "-qc", "local", self.reviewed)
        self.assertEqual(self.record(commit(self.repo, {"z.py": "1\n"})), 2)
        self.assertIn("push", self.err)
        self.assertEqual(self.led.pr(12).get("reviewed"), None)

    def test_a_failure_refuses_and_says_what_to_do(self):
        url = git(self.repo, "remote", "get-url", "origin")
        garbled = mock.patch.object(pr_ready.pr_watch, "fetch", side_effect=json.JSONDecodeError("x", "", 0))
        with garbled:
            self.assertEqual(self.record(self.reviewed), 1)
        self.assertIn("run `reviewed` again", self.err)
        for break_it in (lambda: self.gh.fail.add("number"),
                         lambda: git(self.repo, "remote", "set-url", "origin", os.path.join(self.root, "nowhere"))):
            self.gh.fail.clear()
            git(self.repo, "remote", "set-url", "origin", url)
            break_it()
            self.assertEqual(self.record(self.reviewed), 1)
            self.assertIn("run `reviewed` again", self.err)
            self.assertEqual(self.led.pr(12).get("reviewed"), None)


class Promote(Stubbed):
    def setUp(self):
        super().setUp()
        self.led.set_pr(12, reviewed=SHA)
        self.seen()

    def draft_ready(self):
        row = self.rows()[12]
        self.assertEqual((row["blocker"], row["draft"]), ("ready", True))
        return row

    def test_ready_draft_is_promoted_and_relabelled(self):
        self.assertEqual(promote([self.draft_ready()]), [12])
        self.assertEqual(self.gh.writes(), [
            ["pr", "ready", "12", "-R", "acme/widgets"],
            ["pr", "edit", "12", "-R", "acme/widgets", "--add-label", "ready for review",
             "--remove-label", "step: code review"]])

    def test_failed_gh_ready_is_not_reported_as_promoted(self):
        row = self.draft_ready()
        self.gh.fail.add("ready")
        self.assertEqual(self.quietly(promote, [row]), [])
        self.assertEqual([c[1] for c in self.gh.writes()], ["ready"])
        self.assertIn("ready boom", self.err.getvalue())

    def test_failed_label_swap_still_counts(self):
        row = self.draft_ready()
        self.gh.fail.add("edit")
        self.assertEqual(self.quietly(promote, [row]), [12])
        self.assertIn("edit boom", self.err.getvalue())

    def test_a_rework_or_hold_during_the_fetch_stops_it(self):
        row = self.draft_ready()
        for change in ({"reviewed": None}, {"held_by": "Q-9"}):
            self.led.set_pr(12, reviewed=SHA, held_by=None)
            self.gh.during["number"] = lambda: self.led.set_pr(12, **change)
            self.assertEqual(promote([row]), [], change)
            self.assertEqual(self.gh.writes(), [], change)
            self.assertNotIn("pending_label", self.led.pr(12))

    def test_a_rework_or_hold_during_pr_ready_is_undone(self):
        row = self.draft_ready()
        for change in ({"reviewed": None}, {"held_by": 476}):
            self.led.set_pr(12, reviewed=SHA, held_by=None)
            self.gh.calls.clear()
            self.gh.during["ready"] = lambda: self.led.set_pr(12, **change)
            self.assertEqual(promote([row]), [], change)
            self.assertEqual(self.gh.writes(), [["pr", "ready", "12", "-R", "acme/widgets"],
                                                ["pr", "ready", "12", "--undo", "-R", "acme/widgets"]])
            self.assertNotIn("pending_label", self.led.pr(12))
            self.assertNotIn("promoted", self.led.pr(12))

    def test_a_failed_undo_is_said(self):
        row = self.draft_ready()
        self.gh.during["ready"] = lambda: self.led.set_pr(12, reviewed=None, pending_label=None)  # a rework
        self.gh.fail.add("undo")
        self.assertEqual(self.quietly(promote, [row]), [])
        self.assertIn("undo boom", self.err.getvalue())
        self.assertIn("run `reviewed 12", self.err.getvalue())
        self.assertEqual([c[1] for c in self.gh.writes()], ["ready", "ready"])
        self.assertNotIn("pending_label", self.led.pr(12))  # gone with the review

    def test_a_pr_held_after_a_failed_undo_is_reported_and_labelled_when_the_hold_ends(self):
        row = self.draft_ready()
        self.gh.during["ready"] = lambda: self.led.set_pr(12, held_by=476)
        self.gh.fail.add("undo")
        self.assertEqual(self.quietly(promote, [row]), [])
        self.gh.during.clear()
        self.led.set_pr(12, held_by=None)
        rows = self.left_draft()
        self.assertEqual(promote(rows), [12])
        self.assertEqual([c[1] for c in self.gh.writes()], ["edit"])
        self.assertEqual(promote(rows), [])

    def test_a_late_answer_after_an_undo_is_not_put_back_in_draft(self):
        row = self.draft_ready()
        self.gh.during["ready"] = lambda: self.led.set_pr(12, held_by=476)
        self.assertEqual(promote([row], 1000), [])
        self.gh.during.clear()
        self.gh.prs[476] = node(476)
        self.gh.prs[12] = node(12, draft=False)  # GitHub answers with the state between the two calls
        self.rows(1060)
        self.gh.prs[12] = node(12)
        self.assertEqual(self.rows(1119)[12]["blocker"], "held by #476")
        self.gh.prs[476] = node(476, state="MERGED")
        self.assertEqual(promote([self.rows(1120)[12]], 1120), [12])

    def test_a_rework_while_the_label_is_set_leaves_the_fixing_label(self):
        row = self.draft_ready()

        def rework():
            self.gh.during.clear()
            self.led.set_pr(12, reviewed=None, promoted=None, pending_label=None)
            self.gh.prs[12] = node(12, labels=("ready for review",))
        self.gh.during["edit"] = rework
        self.assertEqual(promote([row]), [])
        self.assertEqual(self.gh.writes()[-1], ["pr", "edit", "12", "-R", "acme/widgets", "--add-label",
                                                "step: fixing review", "--remove-label", "ready for review"])

    def test_a_promotion_that_the_ledger_did_not_keep_is_reported_once(self):
        row, real = self.draft_ready(), Ledger.set_pr

        def full(led, number, **fields):
            if self.gh.writes():
                raise OSError("disk full")
            return real(led, number, **fields)
        with mock.patch.object(Ledger, "set_pr", full):
            reported = self.quietly(promote, [row])
        self.assertIn("disk full", self.err.getvalue())
        rows = self.left_draft()
        reported += promote(rows) + promote(rows)
        self.assertEqual(reported, [12])
        self.assertEqual(self.led.pr(12)["promoted"], SHA)

    def unreadable_after_the_label(self):
        """The next read of the ledger after the label call fails, once."""
        real, state = Ledger.pr, {"left": 1}

        def broken(led, number):
            if state["left"] and any(c[1] == "edit" for c in self.gh.writes()):
                state["left"] = 0
                raise OSError("read boom")
            return real(led, number)
        self.addCleanup(lambda: self.assertEqual(state["left"], 0))
        return mock.patch.object(Ledger, "pr", broken)

    def test_a_failed_read_after_the_label_does_not_lose_the_promotion(self):
        row = self.draft_ready()
        with self.unreadable_after_the_label():
            self.assertEqual(self.quietly(promote, [row]), [12])

    def test_a_failed_read_after_the_label_does_not_lose_a_repair(self):
        rows = self.left_draft()
        self.led.set_pr(12, was_blocked=True)
        with self.unreadable_after_the_label():
            self.assertEqual(self.quietly(pr_ready.ready_again, rows), [12])

    def test_the_label_is_not_tried_forever(self):
        row = self.draft_ready()
        self.gh.fail.add("edit")  # the repo has no such label
        self.assertEqual(self.quietly(promote, [row]), [12])
        rows = self.left_draft()
        for _ in range(30):
            self.assertEqual(self.quietly(promote, rows), [])
        self.assertEqual(len(self.gh.writes()), pr_ready.LABEL_TRIES - 1)
        self.assertNotIn("pending_label", self.led.pr(12))

    def test_one_unknown_pass_seen_by_two_sessions_keeps_the_attempt(self):
        row = self.draft_ready()
        self.gh.fail.add("ready")
        self.quietly(promote, [row], 1000)
        unknown = {**row, "blocker": "checks running", "unknown": True}
        for now, kept in ((1060, True), (1090, True), (1121, False)):
            promote([unknown], now)
            self.assertEqual("promote_failed" in self.led.pr(12), kept, now)

    def test_a_pr_out_of_draft_forgets_its_failed_attempt(self):
        for blocker_now in ("ready", "checks running"):
            row = self.draft_ready()
            self.gh.fail.add("ready")
            self.quietly(promote, [row], 1000)
            self.assertIn("promote_failed", self.led.pr(12))
            promote([{**row, "draft": False, "blocker": blocker_now, "unknown": True}], 1060)
            self.assertNotIn("promote_failed", self.led.pr(12), blocker_now)

    def left_draft(self):
        self.gh.prs[12] = node(12, draft=False)
        self.gh.calls.clear()
        return list(self.rows().values())

    def test_a_failed_label_is_repaired_on_a_later_pass(self):
        row = self.draft_ready()
        self.gh.fail.add("edit")
        self.assertEqual(self.quietly(promote, [row]), [12])
        rows = self.left_draft()
        self.assertEqual(self.quietly(promote, rows), [])  # still failing, not reported twice
        self.gh.fail.clear()
        self.gh.calls.clear()
        self.assertEqual(promote(rows), [])
        self.assertEqual([c[1] for c in self.gh.writes()], ["edit"])
        self.assertIn("ready for review", self.gh.writes()[0])
        self.assertNotIn("pending_label", self.led.pr(12))
        self.gh.calls.clear()
        self.assertEqual(promote(rows), [])
        self.assertEqual(self.gh.calls, [])

    def test_a_timeout_that_worked_is_reported_once_and_labelled(self):
        row = self.draft_ready()

        def time_out():
            raise subprocess.TimeoutExpired("gh", 30)
        self.gh.during["ready"] = time_out
        self.assertEqual(self.quietly(promote, [row]), [])
        rows = self.left_draft()
        self.assertEqual(promote(rows), [12])
        self.assertEqual([c[1] for c in self.gh.writes()], ["edit"])
        self.assertEqual(promote(rows), [])
        self.assertEqual(self.led.pr(12)["promoted"], SHA)

    def test_the_label_waits_until_the_pr_is_ready_again(self):
        row = self.draft_ready()
        self.gh.fail.add("edit")
        self.quietly(promote, [row])
        self.gh.fail.clear()
        rows = self.left_draft()
        self.led.set_pr(12, held_by="Q-9")
        self.assertEqual(promote(rows), [])
        self.assertEqual(promote(self.left_draft()), [])
        self.assertEqual(self.gh.writes(), [])

    def test_only_ready_drafts(self):
        row = self.draft_ready()
        self.assertEqual(promote([{**row, "draft": False}, {**row, "blocker": "checks running"}]), [])
        self.assertEqual(self.gh.writes(), [])

    def test_a_change_since_the_row_stops_it(self):
        row = self.draft_ready()
        changes = (node(12, sha="b" * 40), node(12, checks="FAILURE"), node(12, checks="PENDING"),
                   node(12, mergeable="UNKNOWN"), node(12, draft=False), node(12, state="CLOSED"))
        for changed in changes:
            self.gh.prs[12] = changed
            self.assertEqual(promote([row]), [], changed)
        self.gh.prs[12] = node(12)
        self.gh.fail.add("number")
        self.assertEqual(self.quietly(promote, [row]), [])
        self.gh.fail.clear()
        for change in ({"held_by": 476}, {"held_by": None, "reviewed": None}):
            self.led.set_pr(12, **change)
            self.assertEqual(promote([row]), [], change)
        self.assertEqual(self.gh.writes(), [])

    def test_a_pr_put_back_in_draft_is_not_promoted_again_until_a_new_review(self):
        self.assertEqual(promote([self.draft_ready()]), [12])
        self.assertEqual(promote([self.draft_ready()]), [])
        self.led.set_pr(12, promoted=None)
        self.assertEqual(promote([self.draft_ready()]), [12])

    def test_a_pr_put_back_in_draft_stays_there_whatever_is_pushed(self):
        self.assertEqual(promote([self.draft_ready()], 1000), [12])
        self.gh.prs[12] = node(12, sha="b" * 40)
        self.seen("b" * 40)
        with mock.patch.object(pr_ready, "_fetch_for_review", return_value=True), \
                mock.patch.object(pr_ready, "review_covers", return_value=True):
            row = self.rows(5000)[12]
            self.assertEqual((row["blocker"], row["undone"]), ("put back in draft", True))
            self.gh.calls.clear()
            self.assertEqual(promote([row], 5000), [])
            self.assertEqual(promote([{**row, "blocker": "ready"}], 5000), [])  # a row of an older read
            self.assertEqual(self.gh.writes(), [])
            self.gh.prs[12] = node(12, sha="b" * 40, checks="FAILURE")
            self.assertEqual(self.rows(5001)[12]["blocker"], "checks failing")

    def test_a_late_draft_answer_is_not_yet_put_back(self):
        self.assertEqual(promote([self.draft_ready()], 1000), [12])
        self.assertEqual(self.rows(1119)[12]["blocker"], "ready")
        self.gh.calls.clear()
        self.assertEqual(promote([self.rows(1119)[12]], 1119), [])
        self.assertEqual(self.gh.writes(), [])
        self.assertEqual(self.rows(1120)[12]["blocker"], "put back in draft")

    def test_a_pr_reviewed_again_while_out_of_draft_is_protected_too(self):
        self.gh.prs[12] = node(12, draft=False)
        self.rows(1000)  # `reviewed` cleared the marker, and the PR is seen out of draft
        self.gh.prs[12] = node(12)
        self.assertEqual(self.rows(1001)[12]["blocker"], "put back in draft")

    def test_a_blocked_pr_that_is_ready_again_is_returned_once_and_relabelled(self):
        for bad in ({"mergeable": "CONFLICTING"}, {"checks": "FAILURE"}):
            self.gh.prs[12] = node(12, draft=False, labels=("step: fixing review", "bug"), **bad)
            rows = list(self.rows().values())
            self.gh.calls.clear()
            self.assertEqual(pr_ready.ready_again(rows), [], bad)
            rows = self.left_draft()
            self.gh.fail.add("number")
            self.assertEqual(self.quietly(pr_ready.ready_again, rows), [])  # not lost
            self.gh.fail.clear()
            self.assertEqual(pr_ready.ready_again(rows), [12], bad)
            self.assertEqual([c[1] for c in self.gh.writes()], ["edit"])
            self.assertIn("ready for review", self.gh.writes()[0])
            self.assertEqual(pr_ready.ready_again(self.left_draft()), [])

    def test_status_with_an_older_answer_does_not_make_a_repair_news_again(self):
        self.chdir()
        self.gh.prs[12] = node(12, draft=False, mergeable="CONFLICTING")
        self.rows()
        self.assertEqual(pr_ready.ready_again(self.left_draft()), [12])
        self.gh.prs[12] = node(12, draft=False, mergeable="CONFLICTING")  # the pane's read began before the repair
        self.assertIn("conflict", self.run_cli("status")[1])
        self.assertNotIn("was_blocked", self.led.pr(12))
        self.assertEqual(pr_ready.ready_again(self.left_draft()), [])

    def test_a_failed_read_is_not_a_blocked_pr(self):
        self.gh.prs[12] = node(12, draft=False, sha="b" * 40)
        self.seen("b" * 40)
        for fetched, covered in ((False, False), (True, None)):
            with mock.patch.object(pr_ready, "_fetch_for_review", return_value=fetched), \
                    mock.patch.object(pr_ready, "review_covers", return_value=covered):
                self.assertEqual(self.rows()[12]["blocker"], "needs review")
            self.assertNotIn("was_blocked", self.led.pr(12))
            self.led.set_pr(12, blocker=None)
        with mock.patch.object(pr_ready, "_fetch_for_review", return_value=True), \
                mock.patch.object(pr_ready, "review_covers", return_value=False):
            self.rows()
        self.assertTrue(self.led.pr(12)["was_blocked"])

    def test_a_git_that_can_never_judge_the_review_is_a_blocked_pr(self):  # older than 2.41
        self.gh.prs[12] = node(12, draft=False, sha="b" * 40)
        with mock.patch.object(pr_ready, "_fetch_for_review", return_value=True), \
                mock.patch.object(pr_ready, "review_covers", return_value=None):
            self.rows(1000)
            self.assertNotIn("was_blocked", self.led.pr(12))
            self.rows(1060)
        self.assertTrue(self.led.pr(12)["was_blocked"])

    def test_an_unreadable_hold_is_not_a_blocked_pr(self):
        self.gh.prs[12] = node(12, draft=False)
        self.gh.prs[476] = node(476, state="CLOSED")
        self.led.set_pr(12, held_by=476)
        self.assertEqual(self.rows()[12]["blocker"], "ready")
        self.gh.fail.add("number")
        self.assertEqual(self.quietly(self.rows)[12]["blocker"], "held by #476")
        self.assertNotIn("was_blocked", self.led.pr(12))
        self.gh.fail.clear()
        self.gh.prs[476] = node(476)
        self.assertEqual(self.rows()[12]["blocker"], "held by #476")
        self.assertTrue(self.led.pr(12)["was_blocked"])

    def test_saved_rows_do_not_still_say_draft_after_a_promotion(self):
        row = self.draft_ready()
        self.assertTrue(pr_ready.saved_rows(self.repo, row["since"], 120))
        self.assertEqual(promote([row]), [12])
        self.assertIsNone(pr_ready.saved_rows(self.repo, row["since"], 120))


class Cli(Stubbed):
    def setUp(self):
        super().setUp()
        self.head = commit(self.repo, {"app.py": "1\n"})
        self.gh.prs[12] = node(12, sha=self.head)
        self.chdir()

    def test_reviewed_takes_a_short_sha_and_status_shows_the_risk(self):
        self.led.set_pr(12, promoted=self.head)
        self.seen(self.head)
        self.rows(1000)
        self.assertEqual(self.run_cli("reviewed", "12", "--head", self.head[:8], "--risk", "drops a column")[0], 0)
        self.assertFalse(os.path.exists(pr_ready.saved_path(self.repo)))
        self.assertEqual((self.led.pr(12)["reviewed"], self.led.pr(12).get("promoted")), (self.head, None))
        code, out = self.run_cli("status", "--json")
        row = json.loads(out)[0]
        self.assertEqual((code, row["blocker"], row["risk"]), (0, "ready", "drops a column"))
        code, out = self.run_cli("status")
        self.assertRegex(out, r"^#12 ready \(0m\) draft PR 12 https://\S+ risk: drops a column\n$")

    def test_reviewed_refuses_what_is_not_a_commit(self):
        for sha in ("b" * 40, "HEAD", "main", "abc"):
            self.assertEqual(self.run_cli("reviewed", "12", "--head", sha)[0], 2, sha)
        self.assertEqual(self.led.pr(12), {})

    def test_hold_takes_a_pr_or_a_known_question(self):
        self.assertEqual(self.run_cli("hold", "12", "--after", "#476")[0], 0)
        self.assertEqual(self.led.pr(12)["held_by"], 476)
        q = self.led.add("question", "Ship it?")["id"]
        self.assertEqual(self.run_cli("hold", "12", "--after", q.lower())[0], 0)
        self.assertEqual(self.led.pr(12)["held_by"], q)
        request = self.led.add("request", "x")["id"]
        for bad in ("Q-99", request, "12", "0", "after the release"):
            self.assertEqual(self.run_cli("hold", "12", "--after", bad)[0], 2, bad)
        self.assertEqual(self.led.pr(12)["held_by"], q)

    def test_hold_refuses_a_number_that_is_no_pr(self):
        def no_such_pr():
            raise RuntimeError("gh: Could not resolve to a PullRequest with the number of 476.")
        self.gh.during["number"] = no_such_pr
        self.assertEqual(self.run_cli("hold", "12", "--after", "476")[0], 2)
        self.assertIn("#476 is not a pull request", self.err)
        self.assertEqual(self.led.pr(12), {})
        self.gh.during.clear()
        self.gh.fail.add("number")  # not known: the hold is the safe side
        self.assertEqual(self.run_cli("hold", "12", "--after", "476")[0], 0)
        self.assertIn("could not be checked", self.err)
        self.assertEqual(self.led.pr(12)["held_by"], 476)

    def test_a_rework_keeps_that_the_pr_was_reviewed_once(self):
        self.assertNotIn("ever_reviewed", self.led.pr(12))
        self.run_cli("reviewed", "12", "--head", self.head)
        self.run_cli("rework", "12")
        self.assertEqual((self.led.pr(12).get("reviewed"), self.led.pr(12)["ever_reviewed"]), (None, True))

    def test_rework_clears_the_review_and_swaps_the_labels(self):
        self.gh.prs[12] = node(12, labels=("ready for review", "step: code review", "bug"))
        self.led.set_pr(12, reviewed=self.head, risk="r", promoted=self.head, held_by=476)
        self.assertEqual(self.run_cli("rework", "12")[0], 0)
        self.assertEqual(self.led.pr(12), {"held_by": 476})
        self.assertEqual(self.gh.writes(), [
            ["pr", "ready", "12", "--undo"],
            ["pr", "edit", "12", "-R", "acme/widgets", "--add-label", "step: fixing review",
             "--remove-label", "ready for review", "--remove-label", "step: code review"]])

    def test_rework_keeps_the_fixing_label_it_already_has(self):
        self.gh.prs[12] = node(12, labels=("step: fixing review",))
        self.assertEqual(self.run_cli("rework", "12")[0], 0)
        self.assertEqual(self.gh.writes()[1][5:], ["--add-label", "step: fixing review"])

    def test_rework_with_a_failed_label_swap_still_clears_the_review(self):
        for what in ("edit", "number"):
            self.led.set_pr(12, reviewed=self.head)
            self.gh.fail = {what}
            self.assertEqual(self.run_cli("rework", "12")[0], 0, what)
            self.assertIn("%s boom" % what, self.err)
            self.assertIn("run `rework 12` again", self.err)
            self.assertNotIn("reviewed", self.led.pr(12))

    def test_rework_with_a_failed_undo_leaves_the_labels(self):
        self.led.set_pr(12, reviewed=self.head, pending_label={"reported": True})
        self.gh.fail.add("undo")
        self.assertEqual(self.run_cli("rework", "12")[0], 1)
        self.assertEqual(self.gh.writes(), [["pr", "ready", "12", "--undo"]])
        self.assertEqual(self.led.pr(12), {})

    def test_hold_after_none_removes_the_hold(self):
        self.led.set_pr(12, reviewed=self.head, held_by=476)
        for word in ("none", "None"):
            self.led.set_pr(12, held_by=476)
            self.assertEqual(self.run_cli("hold", "12", "--after", word)[0], 0, word)
            self.assertEqual(self.led.pr(12), {"reviewed": self.head})

    def test_gh_failure_is_not_an_empty_list(self):
        self.gh.fail.add("search")
        code, out = self.run_cli("status", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("search boom", self.err)
        self.gh.fail.clear()
        self.gh.prs.clear()
        self.assertEqual(self.run_cli("status", "--json"), (0, "[]\n"))

    def test_bad_usage(self):
        self.assertEqual(self.run_cli("merge", "12")[0], 2)


class Saved(Stubbed):
    """`status --max-age`: the rows of the last refresh, so a second reader asks GitHub nothing."""

    def setUp(self):
        super().setUp()
        self.chdir()

    def status(self, at, *args):
        with mock.patch.object(pr_ready.time, "time", return_value=at):
            code, out = self.run_cli("status", "--json", *args)
        self.assertEqual(code, 0, self.err)
        return json.loads(out)

    def asked(self, at, *args):
        """True when this read asked GitHub."""
        before = len(self.gh.calls)
        self.status(at, *args)
        return len(self.gh.calls) > before

    def test_fresh_rows_are_served_without_gh(self):
        rows = self.rows(1000)  # as the watchdog saves them
        self.gh.calls.clear()
        self.assertEqual(self.status(1119, "--max-age", "120"), [rows[12]])
        self.assertEqual(self.gh.calls, [])

    def test_old_rows_are_read_live_and_saved_again(self):
        self.rows(1000)
        self.assertTrue(self.asked(1120, "--max-age", "120"))
        self.assertFalse(self.asked(1121, "--max-age", "120"))

    def test_nothing_saved_is_read_live(self):
        self.assertTrue(self.asked(1000, "--max-age", "120"))

    def test_rows_from_the_future_are_read_live(self):
        self.rows(1000)
        self.assertTrue(self.asked(900, "--max-age", "120"))

    def test_status_without_max_age_is_always_live(self):
        self.rows(1000)
        self.assertTrue(self.asked(1001))

    def test_an_empty_list_is_saved_too(self):
        self.gh.prs.clear()
        self.rows(1000)
        self.gh.calls.clear()
        self.assertEqual(self.status(1001, "--max-age", "120"), [])
        self.assertEqual(self.gh.calls, [])

    def test_a_broken_saved_file_is_read_live(self):
        self.rows(1000)
        for text in ("{", "[]", '{"at": "x", "rows": []}', '{"at": 1000}'):
            with open(pr_ready.saved_path(self.repo), "w") as f:
                f.write(text)
            self.assertTrue(self.asked(1001, "--max-age", "120"), text)

    def test_a_failed_save_does_not_fail_the_read(self):
        write = orch_state.write_json_atomic

        def full(path, obj):
            if path == pr_ready.saved_path(self.repo):
                raise OSError("disk full")
            write(path, obj)

        with mock.patch.object(orch_state, "write_json_atomic", full):
            self.assertEqual(self.quietly(self.rows, 1000)[12]["number"], 12)
        self.assertIn("disk full", self.err.getvalue())

    def test_a_write_command_drops_the_saved_rows(self):
        for args in (("hold", "12", "--after", "#4"), ("rework", "12")):
            self.rows(1000)
            self.assertEqual(self.run_cli(*args)[0], 0, self.err)
            self.assertFalse(os.path.exists(pr_ready.saved_path(self.repo)), args)

    def test_max_age_takes_a_number(self):
        self.assertEqual(self.run_cli("status", "--max-age", "soon")[0], 2)


class Fields(unittest.TestCase):
    def test_parse_keeps_title_url_and_base(self):
        got = pr_ready.pr_watch.parse({"data": {"search": {"nodes": [node(12, base_sha=SHA)]}}})[12]
        self.assertEqual((got["title"], got["base"], got["base_sha"]), ("PR 12", "main", SHA))
        self.assertTrue(got["url"].endswith("/pull/12"))
        for field in ("title", "url", "baseRefName", "baseRefOid"):
            self.assertIn(field, pr_ready.pr_watch.FIELDS.split())


if __name__ == "__main__":
    unittest.main()
