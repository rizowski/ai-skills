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

    def on_main(self, files):
        git(self.repo, "switch", "-q", "main")
        commit(self.repo, files)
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

    def test_git_failure_is_not_covered(self):
        self.assertFalse(self.covers("b" * 40))
        self.assertFalse(review_covers(self.repo, self.reviewed, commit(self.repo, {"a": "1\n"}), "nope"))
        self.assertFalse(review_covers(os.path.join(self.root, "gone"), self.reviewed, "b" * 40, "main"))
        with mock.patch.object(pr_ready.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertFalse(self.covers("b" * 40))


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
            if "number" in self.fail or number not in self.prs:
                raise RuntimeError("number boom")
            return json.dumps({"data": {"repository": {"p%d" % number: self.prs[number]}}})
        if args[1] in self.fail:
            raise RuntimeError("%s boom" % args[1])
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


class Fetching(Stubbed):
    """`origin` is a bare repo; the PR head and the new main commits exist only there."""

    def setUp(self):
        super().setUp()
        self.origin = os.path.join(self.root, "origin.git")
        git(self.root, "init", "-q", "--bare", "-b", "main", self.origin)
        git(self.repo, "remote", "add", "origin", self.origin)
        commit(self.repo, {"app.py": lines(10)})
        git(self.repo, "push", "-q", "origin", "main")
        other = os.path.join(self.root, "other")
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


class Cli(Stubbed):
    def setUp(self):
        super().setUp()
        self.head = commit(self.repo, {"app.py": "1\n"})
        self.gh.prs[12] = node(12, sha=self.head)
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pr_ready.main(list(args))
        self.err = err.getvalue()
        return code, out.getvalue()

    def test_reviewed_takes_a_short_sha_and_status_shows_the_risk(self):
        self.led.set_pr(12, promoted=self.head)
        self.seen(self.head)
        self.assertEqual(self.run_cli("reviewed", "12", "--head", self.head[:8], "--risk", "drops a column")[0], 0)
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
            self.assertNotIn("reviewed", self.led.pr(12))

    def test_rework_with_a_failed_undo_leaves_the_labels(self):
        self.led.set_pr(12, reviewed=self.head)
        self.gh.fail.add("ready")
        self.assertEqual(self.run_cli("rework", "12")[0], 1)
        self.assertEqual(self.gh.writes(), [["pr", "ready", "12", "--undo"]])
        self.assertNotIn("reviewed", self.led.pr(12))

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


class Fields(unittest.TestCase):
    def test_parse_keeps_title_url_and_base(self):
        got = pr_ready.pr_watch.parse({"data": {"search": {"nodes": [node(12, base_sha=SHA)]}}})[12]
        self.assertEqual((got["title"], got["base"], got["base_sha"]), ("PR 12", "main", SHA))
        self.assertTrue(got["url"].endswith("/pull/12"))
        for field in ("title", "url", "baseRefName", "baseRefOid"):
            self.assertIn(field, pr_ready.pr_watch.FIELDS.split())


if __name__ == "__main__":
    unittest.main()
