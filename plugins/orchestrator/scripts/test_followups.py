"""Tests for followups.py. Run with `python3 -m unittest` in this folder. A fake `gh` answers on PATH."""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import followups  # noqa: E402

FAKE_GH = """#!{python}
import os, sys
d = os.environ["FAKE_GH_DIR"]
a = sys.argv[1:]
if a[:2] == ["repo", "view"]:
    print("acme/widgets")
elif a[:2] == ["api", "graphql"]:
    q = [x for x in a if x.startswith("q=")][0]
    name = "issues" if "is:issue" in q else "prs"
    sys.stdout.write(open(os.path.join(d, name)).read())
else:
    sys.exit(1)
"""


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def pr(number, days, labels=("ready for review",)):
    return {"__typename": "PullRequest", "number": number, "title": f"PR {number}", "updatedAt": ago(days),
            "labels": {"nodes": [{"name": l} for l in labels]}}


def issue(number, days, linked=None):
    ev = [{"source": {"__typename": "PullRequest", "number": n, "state": s}} for n, s in (linked or [])]
    return {"__typename": "Issue", "number": number, "title": f"Issue {number}", "updatedAt": ago(days),
            "timelineItems": {"nodes": ev}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        os.makedirs(os.path.join(d, "bin"))
        path = os.path.join(d, "bin", "gh")
        with open(path, "w") as f:
            f.write(FAKE_GH.format(python=sys.executable))
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        self.old = dict(os.environ)
        os.environ["PATH"] = os.path.join(d, "bin") + os.pathsep + os.environ["PATH"]
        os.environ["FAKE_GH_DIR"] = d
        os.environ["ORCHESTRATOR_STATE_DIR"] = os.path.join(d, "state")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old)
        self.tmp.cleanup()

    def feed(self, prs, issues):
        for name, nodes in (("prs", prs), ("issues", issues)):
            with open(os.path.join(self.tmp.name, name), "w") as f:
                json.dump({"data": {"search": {"nodes": nodes}}}, f)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = followups.main(list(argv))
        return rc, out.getvalue(), err.getvalue()


class Followups(Base):
    def test_lists_idle_pr_and_issue_with_open_linked_pr(self):
        self.feed([pr(1, 5), pr(2, 1), pr(3, 9, labels=("wip",))],
                  [issue(10, 4, [(11, "OPEN")]), issue(12, 6, [(13, "MERGED")]), issue(14, 7)])
        rc, out, _ = self.run_main()
        self.assertEqual(rc, 0)
        lines = out.strip().splitlines()
        self.assertEqual([l.split()[0] for l in lines], ["#1", "#10"])
        self.assertIn("idle 5d", lines[0])
        self.assertIn("PR #11", lines[1])

    def test_days_and_label_options(self):
        self.feed([pr(1, 5, labels=("blocked",)), pr(2, 5)], [])
        _, out, _ = self.run_main("--days", "6")
        self.assertIn("no follow-ups", out)
        _, out, _ = self.run_main("--label", "blocked")
        self.assertEqual([l.split()[0] for l in out.strip().splitlines()], ["#1"])

    def test_count(self):
        self.feed([pr(1, 5), pr(2, 8)], [])
        self.assertEqual(self.run_main("--count")[1].strip(), "2")

    def test_snooze_hides_until_expiry(self):
        self.feed([pr(1, 5), pr(2, 8)], [])
        rc, out, _ = self.run_main("--snooze", "1", "2")
        self.assertEqual(rc, 0)
        self.assertIn("snoozed", out)
        self.assertEqual(self.run_main("--count")[1].strip(), "1")
        path = os.path.join(self.tmp.name, "state", "followups.json")
        data = json.load(open(path))
        data["acme/widgets"]["1"] = time.time() - 10  # expired
        json.dump(data, open(path, "w"))
        self.assertEqual(self.run_main("--count")[1].strip(), "2")

    def test_bad_usage_and_gh_failure(self):
        self.assertEqual(self.run_main("--snooze", "x", "2")[0], 2)
        self.assertEqual(self.run_main("--snooze", "1", "0")[0], 2)
        self.assertEqual(self.run_main("--bogus")[0], 2)
        self.assertEqual(self.run_main()[0], 4)


if __name__ == "__main__":
    unittest.main()
