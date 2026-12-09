"""Tests for pr_watch.py. Run with `python3 -m unittest` in this folder.

A fake `gh` on PATH answers `repo view` and `api graphql`. Each graphql call
returns the next canned frame from a folder. The last frame repeats at most
REPEATS times; after that gh fails, so a watch that never ends exits 4 instead
of hanging the suite.
"""

import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pr_watch  # noqa: E402

REPEATS = 200

FAKE_GH = """#!{python}
import os, sys
d = os.environ["FAKE_GH_DIR"]
a = sys.argv[1:]
if a[:2] == ["repo", "view"]:
    print("acme/widgets")
    sys.exit(0)
if a[:2] == ["api", "graphql"]:
    n = int(open(os.path.join(d, "count")).read())
    open(os.path.join(d, "count"), "w").write(str(n + 1))
    frames = sorted(f for f in os.listdir(d) if f.startswith("frame"))
    if n >= len(frames) + {repeats}:
        sys.stderr.write("fake gh: no more frames\\n")
        sys.exit(1)
    name = frames[min(n, len(frames) - 1)]
    body = open(os.path.join(d, name)).read()
    if body.strip() == "FAIL":
        sys.stderr.write("boom\\n")
        sys.exit(1)
    print(body)
    sys.exit(0)
sys.exit(1)
"""


def node(number, state="OPEN", mergeable="MERGEABLE", checks="SUCCESS", review=None,
         threads=(), comments=0, reviews=0, labels=("step: review",), sha="abcdef1234567"):
    return {
        "number": number, "state": state, "isDraft": False, "mergeable": mergeable,
        "reviewDecision": review, "headRefOid": sha,
        "labels": {"nodes": [{"name": n} for n in labels]},
        "comments": {"totalCount": comments}, "reviews": {"totalCount": reviews},
        "reviewThreads": {"nodes": [{"isResolved": r} for r in threads]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": checks} if checks else None}}]},
    }


def by_number(*nodes):
    return {"data": {"repository": {f"p{n['number']}": n for n in nodes}}}


def search(*nodes):
    return {"data": {"search": {"nodes": list(nodes)}}}


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        gh = os.path.join(self.tmp, "gh")
        with open(gh, "w") as f:
            f.write(FAKE_GH.format(python=sys.executable, repeats=REPEATS))
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IXUSR)
        with open(os.path.join(self.tmp, "count"), "w") as f:
            f.write("0")
        env = {"PATH": self.tmp + os.pathsep + os.environ["PATH"], "FAKE_GH_DIR": self.tmp}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def frames(self, *docs):
        for i, doc in enumerate(docs):
            with open(os.path.join(self.tmp, f"frame{i:02d}"), "w") as f:
                f.write(doc if isinstance(doc, str) else json.dumps(doc))

    def run_cli(self, *args, sleep=lambda s: None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pr_watch.main_cli(list(args), sleep=sleep)
        self.err = err.getvalue()
        return code, out.getvalue().strip()

    def watch(self, before, after, *args):
        self.frames(by_number(before), by_number(after))
        return self.run_cli("--timeout", "100000", *args, str(before["number"]))

    def test_snapshot_one_line_per_pr_exit_0(self):
        self.frames(by_number(node(7, review="APPROVED", threads=(False, True), comments=2),
                              node(8, checks=None, mergeable="CONFLICTING")))
        code, out = self.run_cli("--snapshot", "7", "8")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("#7 OPEN merge=MERGEABLE checks=SUCCESS review=APPROVED threads=1 comments=2", lines[0])
        self.assertIn("labels=step: review sha=abcdef1", lines[0])
        self.assertIn("checks=NONE", lines[1])

    def test_snapshot_all_open_uses_search(self):
        self.frames(search(node(3), node(4)))
        code, out = self.run_cli("--snapshot")
        self.assertEqual((code, len(out.splitlines())), (0, 2))

    def test_check_failed_exit_10(self):
        code, out = self.watch(node(1, checks="PENDING"), node(1, checks="FAILURE"))
        self.assertEqual(code, 10)
        self.assertEqual(out, "#1 check failed")

    def test_review_comment_thread_exit_11(self):
        for after in (node(1, reviews=1), node(1, comments=1), node(1, threads=(False,)),
                      node(1, review="CHANGES_REQUESTED")):
            self.setUp()
            code, out = self.watch(node(1), after)
            self.assertEqual(code, 11, out)
            self.assertEqual(len(out.splitlines()), 1)

    def test_conflict_exit_12(self):
        code, out = self.watch(node(1), node(1, mergeable="CONFLICTING"))
        self.assertEqual((code, out), (12, "#1 has a merge conflict"))

    def test_merged_exit_13_and_closed_exit_14(self):
        self.assertEqual(self.watch(node(1), node(1, state="MERGED"))[0], 13)
        self.setUp()
        self.assertEqual(self.watch(node(1), node(1, state="CLOSED"))[0], 14)

    def test_merge_beats_failed_check(self):
        code, _ = self.watch(node(1), node(1, state="MERGED", checks="FAILURE"))
        self.assertEqual(code, 13)

    def test_existing_failure_is_not_a_change(self):
        self.frames(by_number(node(1, checks="FAILURE")), by_number(node(1, checks="FAILURE")))
        code, out = self.run_cli("--timeout", "0.001", "1")
        self.assertEqual(code, 3)

    def test_failure_recovery_failure_again_is_seen(self):
        # The baseline is already failing; a rerun goes pending and fails again.
        self.frames(by_number(node(1, checks="FAILURE")), by_number(node(1, checks="PENDING")),
                    by_number(node(1, checks="FAILURE")))
        code, out = self.run_cli("--timeout", "100000", "1")
        self.assertEqual((code, out), (10, "#1 check failed"))

    def test_conflict_through_unknown_is_not_a_new_conflict(self):
        # UNKNOWN means GitHub is still computing it: the last known value (CONFLICTING) stays
        # in the baseline, so the same standing conflict does not fire 12 again.
        self.frames(by_number(node(1, mergeable="CONFLICTING")), by_number(node(1, mergeable="UNKNOWN")),
                    by_number(node(1, mergeable="CONFLICTING")))
        self.assertEqual(self.run_cli("--timeout", "0.5", "1")[0], 3)

    def test_thread_resolved_and_new_one_is_seen(self):
        self.frames(by_number(node(1, threads=(False,))), by_number(node(1, threads=(True,))),
                    by_number(node(1, threads=(True, False))))
        self.assertEqual(self.run_cli("--timeout", "100000", "1")[0], 11)

    def test_checks_green_exit_18(self):
        code, out = self.watch(node(1, checks="PENDING"), node(1, checks="SUCCESS"))
        self.assertEqual((code, out), (18, "#1 all checks pass"))

    def test_approval_dismissed_exit_15(self):
        code, out = self.watch(node(1, review="APPROVED"), node(1, review="REVIEW_REQUIRED"))
        self.assertEqual(code, 15)
        self.assertIn("APPROVED to REVIEW_REQUIRED", out)

    def test_draft_to_ready_exit_16(self):
        before = node(1)
        before["isDraft"] = True
        code, out = self.watch(before, node(1))
        self.assertEqual((code, out), (16, "#1 is ready for review"))

    def test_new_head_sha_exit_17(self):
        code, out = self.watch(node(1), node(1, sha="fedcba98765432"))
        self.assertEqual((code, out), (17, "#1 has a new head commit fedcba9"))

    def test_precedence_failure_beats_new_sha(self):
        code, _ = self.watch(node(1), node(1, sha="fedcba98765432", checks="FAILURE"))
        self.assertEqual(code, 10)

    def test_no_change_times_out_exit_3(self):
        self.frames(by_number(node(1)))
        code, out = self.run_cli("--timeout", "0.001", "1")
        self.assertEqual(code, 3)

    def test_open_mode_finds_merged_pr_that_left_the_search(self):
        self.frames(search(node(5)), search(), by_number(node(5, state="MERGED")))
        code, out = self.run_cli("--timeout", "100000")
        self.assertEqual((code, out), (13, "#5 merged"))

    def test_gh_failing_three_times_exit_4(self):
        self.frames(by_number(node(1)), "FAIL")
        code, out = self.run_cli("--timeout", "100000", "1")
        self.assertEqual(code, 4)

    def test_all_prs_already_done_at_baseline_exit_at_once(self):
        slept = []
        self.frames(by_number(node(1, state="MERGED"), node(2, state="CLOSED")))
        code, out = self.run_cli("--timeout", "100000", "1", "2", sleep=slept.append)
        self.assertEqual((code, out, slept), (13, "#1 is already merged", []))
        self.setUp()
        self.frames(by_number(node(2, state="CLOSED")))
        code, out = self.run_cli("2", sleep=slept.append)
        self.assertEqual((code, slept), (14, []))
        self.assertIn("closed", out)

    def test_one_open_pr_among_done_ones_still_watches(self):
        self.frames(by_number(node(1, state="MERGED"), node(2)), by_number(node(1, state="MERGED"), node(2, checks="FAILURE")))
        code, out = self.run_cli("--timeout", "100000", "1", "2")
        self.assertEqual((code, out), (10, "#2 check failed"))

    def test_all_failures_go_to_stderr(self):
        self.frames(by_number(node(1)), "FAIL")
        code, out = self.run_cli("--timeout", "100000", "1")
        self.assertEqual((code, out), (4, ""))
        self.assertEqual(self.err.count("pr_watch: gh failed"), 4)
        self.assertIn("boom", self.err)

    def test_timeout_never_sleeps_past_the_deadline(self):
        slept = []
        self.frames(by_number(node(1)))
        code, _ = self.run_cli("--interval", "60", "--timeout", "1", "1", sleep=slept.append)
        self.assertEqual(code, 3)
        self.assertTrue(slept and max(slept) <= 1)

    def test_gh_calls_get_a_timeout_near_the_remaining_time(self):
        timeouts = []
        real = pr_watch.fetch
        def spy(slug, numbers, timeout=None):
            timeouts.append(timeout)
            return real(slug, numbers, timeout)
        self.frames(by_number(node(1)))
        with mock.patch.object(pr_watch, "fetch", spy):
            self.run_cli("--timeout", "1", "1", sleep=lambda s: None)
        self.assertEqual(timeouts[0], None)  # the baseline
        self.assertTrue(all(t <= 5 for t in timeouts[1:] if t))

    def test_search_cap_warns_on_stderr(self):
        self.frames(search(*[node(n) for n in range(1, 51)]))
        code, _ = self.run_cli("--snapshot")
        self.assertEqual(code, 0)
        self.assertIn("hit its cap of 50", self.err)
        self.setUp()
        self.frames(search(node(1)))
        self.run_cli("--snapshot")
        self.assertNotIn("cap", self.err)

    def test_owner_and_name_are_sent_as_strings(self):
        calls = []
        with mock.patch.object(pr_watch, "gh", lambda args, timeout=None: calls.append(args) or "{\"data\": {}}"):
            pr_watch.fetch("1234/5678", [3])
        args = calls[0]
        self.assertNotIn("-F", args)
        self.assertIn("owner=1234", args)
        self.assertIn("name=5678", args)

    def test_gh_failing_at_start_exit_4(self):
        self.frames("FAIL")
        self.assertEqual(self.run_cli("--snapshot", "1")[0], 4)

    def test_every_change_of_one_poll_is_printed_and_green_is_not_lost(self):
        self.frames(by_number(node(1, checks="PENDING"), node(2, checks="PENDING")),
                    by_number(node(1, checks="FAILURE"), node(2, checks="SUCCESS", sha="fedcba98765432")))
        code, out = self.run_cli("--timeout", "100000", "1", "2")
        self.assertEqual(code, 10)
        self.assertEqual(out.splitlines(), ["#1 check failed", "#2 has a new head commit fedcba9", "#2 all checks pass"])

    def test_unknown_mergeable_keeps_a_standing_conflict_quiet(self):
        self.frames(by_number(node(1, mergeable="CONFLICTING")), by_number(node(1, mergeable="UNKNOWN")),
                    by_number(node(1, mergeable="CONFLICTING")))
        code, out = self.run_cli("--timeout", "0.5", "1")
        self.assertEqual((code, out), (3, "no change after 0s"))

    def test_fake_gh_runs_out_instead_of_hanging(self):
        self.frames(by_number(node(1)))
        code, _ = self.run_cli("--timeout", "100000", "1")
        self.assertEqual(code, 4)
        self.assertIn("no more frames", self.err)


if __name__ == "__main__":
    unittest.main()
