"""Tests for pr_watch.py. Run with `python3 -m unittest` in this folder.

A fake `gh` on PATH answers `repo view` and `api graphql`. Each graphql call
returns the next canned frame from a folder, and the last frame repeats.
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
            f.write(FAKE_GH.format(python=sys.executable))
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

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = pr_watch.main_cli(list(args), sleep=lambda s: None)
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

    def test_gh_failing_at_start_exit_4(self):
        self.frames("FAIL")
        self.assertEqual(self.run_cli("--snapshot", "1")[0], 4)


if __name__ == "__main__":
    unittest.main()
