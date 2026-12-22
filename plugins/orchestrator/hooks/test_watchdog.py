"""Tests for the watchdog hook. Run: cd plugins/orchestrator/hooks && python3 -m unittest test_watchdog

No test calls the network: tick tests replace `orch_state.gh`, process tests point
ORCHESTRATOR_GH at a stub script."""

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
import orch_state  # noqa: E402
import watchdog  # noqa: E402
from ledger import Ledger  # noqa: E402
from test_pr_ready import SHA, Gh, git, node  # noqa: E402

URL = "https://github.com/acme/widgets/pull/476"
RISK = "cannot be undone"


class ThreadGh(Gh):
    """Gh that also answers the query for the authors of review threads."""

    def __init__(self, *nodes):
        super().__init__(*nodes)
        self.threads = []

    def __call__(self, args, timeout=30):
        if any("$number" in a for a in args):
            self.calls.append(list(args))
            return json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": self.threads}}}}})
        return super().__call__(args, timeout)


def thread(mine, at, resolved=False):
    return {"isResolved": resolved, "comments": {"nodes": [{"viewerDidAuthor": mine, "createdAt": at}]}}


def activity(n, comments=0, reviews=0, mine=False, threads=0):
    n["comments"] = {"totalCount": comments, "nodes": [{"viewerDidAuthor": mine}] if comments else []}
    n["reviews"] = {"totalCount": reviews, "nodes": [{"viewerDidAuthor": mine}] if reviews else []}
    n["reviewThreads"] = {"nodes": [{"isResolved": False}] * threads}
    return n


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.state_dir = os.path.join(self.root, "state")
        os.makedirs(self.state_dir)
        self.repo = os.path.join(self.root, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
        env = mock.patch.dict(os.environ, {"ORCHESTRATOR_STATE_DIR": self.state_dir})
        env.start()
        self.addCleanup(env.stop)


class Ticks(Temp):
    def setUp(self):
        super().setUp()
        self.gh = ThreadGh(node(476))
        patcher = mock.patch.object(orch_state, "gh", self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)
        sweep = mock.patch.object(watchdog, "run_sweep")
        self.sweep = sweep.start()
        self.addCleanup(sweep.stop)
        self.led = Ledger(self.repo)
        self.st = {"cwd": self.repo}

    def tick(self, minute=0):
        self.err = io.StringIO()
        with mock.patch.object(sys, "stderr", self.err):
            lines = watchdog.tick(self.st, 100000 + minute * 60)
        # The state goes to a file between two polls, so it has to survive JSON.
        self.st = json.loads(json.dumps(self.st))
        return lines

    def reviewed(self, **fields):
        self.led.set_pr(476, reviewed=SHA, head=SHA, head_since=0, **fields)

    def quiet_pr(self):
        """A non-draft PR that is ready: nothing to promote and nothing that stalls."""
        self.reviewed()
        self.gh.prs[476] = node(476, draft=False)

    def test_promotion_wakes_with_the_link(self):
        self.reviewed(risk=RISK)
        self.assertEqual(self.tick(), ["#476 is ready to merge: %s. Risk: %s" % (URL, RISK)])
        self.gh.prs[476] = node(476, draft=False)
        self.assertEqual(self.tick(1), [])

    def test_stalled_draft_wakes_and_backs_off(self):
        self.tick()
        wakes = [m for m in (59, 60, 61, 180, 181, 419, 420, 659, 660) if self.tick(m)]
        self.assertEqual(wakes, [60, 180, 420, 660])  # 60, 120, then capped at 240

    def test_stall_line_names_the_pr_blocker_and_age(self):
        self.gh.prs[477] = node(477, mergeable="CONFLICTING")
        self.tick()
        self.assertEqual(self.tick(60), ["#476 is stalled: needs review for 1h: %s" % URL,
                                         "#477 is stalled: conflict for 1h: %s" % URL.replace("476", "477")])

    def test_a_new_blocker_resets_the_stall(self):
        self.tick()
        self.assertTrue(self.tick(60))
        self.gh.prs[476] = node(476, mergeable="CONFLICTING")
        self.tick(61)
        self.assertEqual(self.tick(120), [])
        self.assertIn("conflict for 1h", self.tick(121)[0])

    def test_ready_never_stalls(self):
        self.quiet_pr()
        self.assertEqual([self.tick(m) for m in (0, 60, 600)], [[], [], []])

    STUCK = "#476 is ready but still a draft: `gh pr ready` keeps failing. %s (last error: ready boom)" % URL

    def stuck_draft(self):
        self.reviewed()
        self.gh.fail.add("ready")
        self.assertEqual(self.tick(), [])

    def test_a_ready_draft_that_cannot_be_promoted_stalls(self):
        self.stuck_draft()
        wakes = {m: lines for m in (59, 60, 61, 179, 180, 419, 420, 659, 660) if (lines := self.tick(m))}
        self.assertEqual(wakes, {m: [self.STUCK] for m in (60, 180, 420, 660)})

    def test_one_unknown_pass_does_not_restart_the_stuck_draft_clock(self):
        self.stuck_draft()
        for minute, mergeable in ((30, "UNKNOWN"), (31, "MERGEABLE"), (60, "UNKNOWN")):
            self.gh.prs[476] = node(476, mergeable=mergeable)
            self.assertEqual(self.tick(minute), [], minute)
        self.gh.prs[476] = node(476)
        self.assertEqual(self.tick(61), [self.STUCK])

    def test_a_lasting_unknown_is_not_silent(self):
        self.stuck_draft()
        self.gh.prs[476] = node(476, mergeable="UNKNOWN")
        self.assertEqual([self.tick(30), self.tick(31)], [[], []])
        self.assertIn("checks running", self.tick(95)[0])

    def test_a_stuck_draft_that_gets_promoted_only_says_it_is_ready(self):
        self.stuck_draft()
        self.gh.fail.clear()
        self.assertEqual(self.tick(90), ["#476 is ready to merge: %s" % URL])
        self.assertNotIn("promote_error", self.led.pr(476))

    def test_one_unknown_pass_on_a_ready_pr_is_no_news(self):
        self.quiet_pr()
        self.tick()
        self.gh.prs[476] = node(476, draft=False, mergeable="UNKNOWN")
        self.assertEqual(self.tick(70), [])
        self.gh.prs[476] = node(476, draft=False)
        self.assertEqual([self.tick(71), self.tick(200)], [[], []])

    def test_unknown_does_not_restart_a_stall_or_repeat_a_conflict(self):
        self.gh.prs[476] = node(476, mergeable="CONFLICTING")
        self.tick()
        self.gh.prs[476] = node(476, mergeable="UNKNOWN")
        self.assertEqual(self.tick(30), [])
        self.gh.prs[476] = node(476, mergeable="CONFLICTING")
        self.assertIn("conflict for 1h", self.tick(60)[0])

    def test_unknown_mergeable_never_promotes(self):
        self.reviewed()
        self.gh.prs[476] = node(476, mergeable="UNKNOWN")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.gh.writes(), [])

    def test_an_open_question_hold_never_stalls(self):
        q = self.led.add("question", "Ship it?")["id"]
        self.reviewed(held_by=q)
        self.assertEqual([self.tick(m) for m in (0, 60, 600)], [[], [], []])
        self.led.resolve(q, "working")
        self.assertIn("held by question %s" % q, self.tick(601)[0])

    def test_merge_opens_a_landing(self):
        self.quiet_pr()
        self.tick()
        self.gh.prs[476] = node(476, draft=False, state="MERGED")
        self.assertIn("#476 merged. Follow the deploy, then close its task (L-1).", self.tick(1))
        self.assertEqual([(i["kind"], i["ref"]) for i in self.led.open_items()], [("landing", URL)])
        self.assertEqual(self.led.pr(476)["closed"], "merged")
        self.assertEqual(self.tick(2), [])

    def test_merge_while_no_session_ran_is_found(self):
        self.led.set_pr(476, blocker="ready")
        self.gh.prs[476] = node(476, state="MERGED")
        self.assertEqual(self.tick(), ["#476 merged. Follow the deploy, then close its task (L-1)."])

    def test_two_sessions_open_one_landing(self):
        self.quiet_pr()
        other = {"cwd": self.repo}
        self.tick()
        watchdog.tick(other, 100000)
        self.gh.prs[476] = node(476, state="MERGED")
        self.assertTrue(self.tick(1))
        self.led.resolve("L-1", "done")
        self.assertEqual(watchdog.tick(other, 100120), [])
        self.assertEqual(len(self.led.find(["merged"])), 1)

    def test_closed_without_merging(self):
        self.quiet_pr()
        self.tick()
        self.gh.prs[476] = node(476, state="CLOSED")
        self.assertEqual(self.tick(1), ["#476 was closed without merging: %s" % URL])
        self.assertEqual(self.led.open_items(), [])
        self.assertEqual(self.tick(2), [])
        self.gh.prs[476] = node(476, draft=False)  # reopened
        self.tick(3)
        self.assertNotIn("closed", self.led.pr(476))

    def test_a_missing_pr_that_cannot_be_read_is_tried_again(self):
        self.led.set_pr(476, blocker="ready")
        self.gh.prs[476] = node(476, state="MERGED")
        self.gh.fail.add("number")
        self.assertEqual(self.tick(), [])
        self.gh.fail.clear()
        self.assertTrue(self.tick(1))

    def test_failed_check_and_conflict_wake(self):
        self.quiet_pr()
        self.tick()
        self.gh.prs[476] = node(476, draft=False, checks="FAILURE")
        self.assertEqual(self.tick(1), ["#476 check failed: %s" % URL])
        self.gh.prs[476] = node(476, draft=False, mergeable="CONFLICTING")
        self.assertEqual(self.tick(2), ["#476 has a merge conflict: %s" % URL])

    def test_push_green_and_ready_for_review_do_not_wake(self):
        self.gh.prs[476] = node(476, checks="PENDING")
        self.tick()
        self.gh.prs[476] = node(476, draft=False, sha="b" * 40)
        self.assertEqual(self.tick(1), [])

    def test_own_comment_review_and_thread_stay_quiet(self):
        self.quiet_pr()
        self.tick()
        self.gh.threads = [thread(True, "2026-01-02T00:00:00Z"), thread(False, "2026-01-01T00:00:00Z")]
        self.gh.prs[476] = activity(node(476, draft=False), comments=1, reviews=1, mine=True, threads=1)
        self.assertEqual(self.tick(1), [])

    def test_others_comment_review_and_thread_wake(self):
        self.quiet_pr()
        self.tick()
        self.gh.prs[476] = activity(node(476, draft=False), comments=1)
        self.assertEqual(self.tick(1), ["#476 new comment: %s" % URL])
        self.gh.prs[476] = activity(node(476, draft=False), comments=1, reviews=1)
        self.assertEqual(self.tick(2), ["#476 new review: %s" % URL])
        self.gh.threads = [thread(False, "2026-01-02T00:00:00Z"), thread(True, "2026-01-03T00:00:00Z", True)]
        self.gh.prs[476] = activity(node(476, draft=False), comments=1, reviews=1, threads=1)
        self.assertEqual(self.tick(3), ["#476 new unresolved thread: %s" % URL])

    def test_draft_again_at_the_promoted_head_is_told_once(self):
        self.reviewed()
        self.assertTrue(self.tick())
        self.assertEqual(len(self.gh.writes()), 2)  # ready, label
        lines = self.tick(1)  # the stub still says draft: someone put it back
        self.assertEqual(len(lines), 1)
        self.assertIn("#476 is back in draft", lines[0])
        self.assertIn(URL, lines[0])
        # Someone chose the draft state: it does not stall as a stuck promotion.
        self.assertEqual([self.tick(m) for m in (2, 60, 180, 600)], [[]] * 4)
        self.assertEqual(len(self.gh.writes()), 2)

    def test_gh_failure_is_quiet_until_the_tenth(self):
        self.gh.fail.add("search")
        self.assertEqual([bool(self.tick(m)) for m in range(10)], [False] * 9 + [True])
        self.assertEqual([self.tick(m) for m in range(10, 40)], [[]] * 30)
        self.gh.fail.clear()
        self.quiet_pr()
        self.tick(40)
        self.gh.fail.add("search")
        self.assertEqual([bool(self.tick(m)) for m in range(41, 51)], [False] * 9 + [True])

    def test_the_same_line_does_not_wake_again(self):
        self.quiet_pr()
        self.tick()
        baseline = json.loads(json.dumps(self.st["snapshot"]))
        self.gh.prs[476] = node(476, draft=False, checks="FAILURE")
        self.assertTrue(self.tick(1))
        self.st["snapshot"] = baseline  # as if a bug lost the new baseline
        self.assertEqual(self.tick(2), [])
        self.st["snapshot"] = baseline
        self.gh.prs[476] = node(476, draft=False, checks="FAILURE", sha="b" * 40)
        self.led.set_pr(476, reviewed="b" * 40)
        self.assertTrue(self.tick(3))  # the same words about a new head are news

    def test_a_poll_another_session_holds_is_skipped(self):
        self.reviewed()
        with orch_state.file_lock(watchdog.repo_path(self.repo, "lock"), 0) as locked:
            self.assertTrue(locked)
            self.assertEqual(self.tick(), [])
        self.assertEqual(self.gh.calls, [])
        self.assertTrue(self.tick(1))

    def test_sweep_runs_once_an_hour_per_repo(self):
        self.tick()
        self.tick(59)
        watchdog.tick({"cwd": self.repo}, 100000 + 120)
        self.assertEqual(self.sweep.call_count, 1)
        self.tick(60)
        self.assertEqual(self.sweep.call_count, 2)


class Wake(Temp):
    def test_only_the_news_reaches_the_session(self):
        def tick(state, now):
            print("pr_ready: #1 was not marked ready: boom", file=sys.stderr)
            return ["news"]

        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        err = io.StringIO()
        with mock.patch.object(watchdog, "tick", tick), mock.patch.object(sys, "stderr", err), \
                mock.patch.object(watchdog.guard_lib, "has_marker", return_value=True), \
                self.assertRaises(SystemExit) as exited:
            watchdog._watch(os.path.join(self.state_dir, "watchdog", "s1.json"),
                            {"cwd": self.repo, "session": "s1", "parent": os.getpid()}, resumed=False)
        self.assertEqual((exited.exception.code, err.getvalue()), (2, "news\n"))


class Sweep(unittest.TestCase):
    def test_runs_the_stale_sweep_and_ignores_a_failure(self):
        with mock.patch.object(watchdog.subprocess, "run", side_effect=OSError("boom")) as run:
            watchdog.run_sweep("/tmp")
        args = run.call_args[0][0]
        self.assertEqual(args[-6:], ["--stale", "1", "--apply", "--quiet", "--budget", "60"])
        self.assertTrue(args[2].endswith("worktree_sweep.py"))


class SessionPid(unittest.TestCase):
    TABLE = {10: (9, "python3"), 9: (8, "/bin/sh"), 8: (7, "/opt/x/claude"), 7: (6, "zsh"),
             6: (5, "claude"), 5: (1, "login")}

    def test_the_nearest_claude_wins_over_an_inherited_hint(self):
        self.assertEqual(watchdog.session_pid(self.TABLE, 10, 6), 8)

    def test_a_hint_that_is_an_ancestor_counts(self):
        self.assertEqual(watchdog.session_pid(self.TABLE, 10, 9), 9)

    def test_without_a_match_it_is_the_parent(self):
        self.assertEqual(watchdog.session_pid({10: (9, "python3"), 9: (1, "sh")}, 10, 4242), 9)


FAKE_GH = """#!%s
import json, os, sys
if os.path.exists(os.environ["FAKE_GH_DOWN"]):
    sys.exit("down")
if sys.argv[1:3] == ["repo", "view"]:
    print("acme/widgets")
else:
    print(json.dumps({"data": {"search": {"nodes": []}}}))
""" % sys.executable


class Process(Temp):
    def setUp(self):
        super().setUp()
        gh = os.path.join(self.root, "gh-stub")
        with open(gh, "w") as f:
            f.write(FAKE_GH)
        os.chmod(gh, 0o755)
        self.down = os.path.join(self.root, "down")
        self.env = dict(os.environ, ORCHESTRATOR_STATE_DIR=self.state_dir, ORCHESTRATOR_GH=gh,
                        ORCHESTRATOR_WATCHDOG_POLL="0.1", FAKE_GH_DOWN=self.down,
                        HOME=os.path.join(self.root, "home"))
        self.env.pop("CLAUDE_PID", None)
        os.makedirs(os.path.join(self.state_dir, "sessions"))
        self.marker = os.path.join(self.state_dir, "sessions", "s1")
        open(self.marker, "w").close()
        self.lock = os.path.join(self.state_dir, "watchdog", "s1.lock")
        self.procs = []
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stderr.close()

    def payload(self, **extra):
        return json.dumps(dict({"session_id": "s1", "cwd": self.repo, "hook_event_name": "Stop"}, **extra))

    def start(self, **extra):
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "watchdog.py")], stdin=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=self.env)
        self.procs.append(p)
        p.stdin.write(self.payload(**extra))
        p.stdin.close()
        return p

    def held(self):
        if not os.path.exists(self.lock):
            return False
        with orch_state.file_lock(self.lock, 0) as got:
            return not got

    def until(self, check, seconds=5):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.02)
        return False

    def quiet_exit(self, p, seconds=5):
        self.assertEqual(p.wait(timeout=seconds), 0)
        return p.stderr.read()

    def test_second_instance_exits(self):
        first = self.start()
        self.assertTrue(self.until(self.held))
        self.assertEqual(self.quiet_exit(self.start(), 2), "")
        self.assertIsNone(first.poll())

    def test_starts_on_a_stop_that_is_already_active(self):
        self.start(stop_hook_active=True)
        self.assertTrue(self.until(self.held))

    def test_does_nothing_for_a_subagent_without_a_marker_or_a_remote(self):
        self.assertEqual(self.quiet_exit(self.start(agent_id="a1")), "")
        os.remove(self.marker)
        self.assertEqual(self.quiet_exit(self.start()), "")
        open(self.marker, "w").close()
        git(self.repo, "remote", "remove", "origin")
        self.assertEqual(self.quiet_exit(self.start()), "")
        self.assertFalse(os.path.exists(self.lock))

    def test_config_switches_it_off_under_both_names(self):
        for key in ("watchdog", "stop_watch"):
            with open(os.path.join(self.state_dir, "config.json"), "w") as f:
                json.dump({key: False}, f)
            self.assertEqual(self.quiet_exit(self.start()), "", key)

    def test_exits_when_the_marker_is_removed(self):
        p = self.start()
        self.assertTrue(self.until(self.held))
        os.remove(self.marker)
        self.quiet_exit(p)

    def test_exits_when_it_is_switched_off(self):
        p = self.start()
        self.assertTrue(self.until(self.held))
        with open(os.path.join(self.state_dir, "config.json"), "w") as f:
            json.dump({"watchdog": False}, f)
        self.quiet_exit(p)

    def fake_claude(self, command):
        """A process that plays claude: it starts the watchdog through `command` and waits."""
        code = ("import os, subprocess, sys, time\n"
                "env = dict(os.environ, CLAUDE_PID=str(os.getpid()))\n"
                "p = subprocess.Popen(sys.argv[2:], stdin=subprocess.PIPE, text=True, env=env)\n"
                "p.stdin.write(sys.argv[1]); p.stdin.close(); time.sleep(60)\n")
        parent = subprocess.Popen([sys.executable, "-c", code, self.payload(), *command],
                                  stderr=subprocess.PIPE, text=True, env=self.env, start_new_session=True)
        self.procs.append(parent)
        self.addCleanup(self.kill_group, parent.pid)
        return parent

    def kill_group(self, pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def test_exits_when_the_parent_dies(self):
        script = os.path.join(HERE, "watchdog.py")
        for name, command in (("direct", [sys.executable, script]),
                              ("under sh", ["/bin/sh", "-c", '"$0" "$1"; true', sys.executable, script])):
            parent = self.fake_claude(command)
            self.assertTrue(self.until(self.held), name)
            parent.kill()
            parent.wait()
            self.assertTrue(self.until(lambda: not self.held()), name)

    def test_recycles_and_keeps_its_parent_and_state(self):
        self.env["ORCHESTRATOR_WATCHDOG_RECYCLE"] = "0.2"
        parent = self.fake_claude([sys.executable, os.path.join(HERE, "watchdog.py")])
        self.assertTrue(self.until(self.held))

        def resumed():
            out = subprocess.run(["ps", "-A", "-o", "args="], capture_output=True, text=True).stdout
            return any("watchdog.py --state %s" % self.state_dir in line for line in out.splitlines())

        self.assertTrue(self.until(resumed))
        self.assertTrue(self.until(self.held))
        parent.kill()
        parent.wait()
        self.assertTrue(self.until(lambda: not self.held()))

    def test_an_outage_wakes_with_exit_2_and_not_again(self):
        open(self.down, "w").close()
        p = self.start()
        self.assertEqual(p.wait(timeout=10), 2)
        self.assertIn("gh failed 10 times in a row", p.stderr.read())
        again = self.start()
        time.sleep(1.5)
        self.assertIsNone(again.poll())

    def test_a_bug_writes_one_line_and_exits_0(self):
        os.makedirs(os.path.join(self.state_dir, "watchdog", "s1.json"))  # the state cannot be saved
        open(self.down, "w").close()
        err = self.quiet_exit(self.start())
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertIn("orchestrator watchdog", err)


if __name__ == "__main__":
    unittest.main()
