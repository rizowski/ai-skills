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


def thread(name, mine, reply=1, resolved=False):
    """A review thread as the thread query answers it. `reply` numbers its latest comment."""
    return {"id": name, "isResolved": resolved,
            "comments": {"nodes": [{"id": "%s-%d" % (name, reply), "viewerDidAuthor": mine}]}}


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

    def test_a_label_that_could_not_be_set_is_said_once_with_the_promotion_or_the_repair(self):
        self.reviewed()
        self.gh.fail.add("edit")
        note = 'The label "ready for review" could not be set.'
        line, = self.tick()
        self.assertIn("#476 is ready to merge: ", line)
        self.assertIn(note, line)
        self.gh.prs[476] = node(476, draft=False)
        self.assertEqual([self.tick(m) for m in range(1, 31)], [[]] * 30)
        self.gh.prs[476] = node(476, draft=False, checks="FAILURE")
        self.tick(31)
        self.gh.prs[476] = node(476, draft=False)
        line, = self.tick(32)
        self.assertIn("ready to merge again", line)
        self.assertIn(note, line)

    def test_a_failed_read_for_the_label_note_keeps_the_promotion(self):
        self.reviewed()
        with mock.patch.object(watchdog.pr_ready, "label_is_missing", side_effect=OSError("boom")):
            self.assertIn("#476 is ready to merge", self.tick()[0])

    def test_a_stall_wakes_and_backs_off(self):
        self.reviewed()
        self.gh.prs[476] = node(476, checks="PENDING")
        self.tick()
        wakes = [m for m in (59, 60, 61, 180, 181, 419, 420, 659, 660, 900) if self.tick(m)]
        self.assertEqual(wakes, [60, 180, 420, 660, 900])  # 60, 120, then capped at 240

    LATER = (59, 60, 61, 180, 420, 660, 900, 5000)

    def test_a_draft_that_was_never_reviewed_is_reported_three_times_per_head(self):
        self.tick()
        self.assertEqual([m for m in self.LATER if self.tick(m)], [60, 180, 420])
        self.gh.prs[476] = node(476, sha="b" * 40)
        self.assertEqual([m for m in (5001, 5060, 5061, 5181, 5421, 5661, 9000) if self.tick(m)], [5061, 5181, 5421])

    def test_another_blocker_of_the_same_head_does_not_start_the_three_reports_again(self):
        self.tick()
        self.assertTrue(self.tick(60) and self.tick(180))
        self.gh.prs[476] = node(476, checks="FAILURE")
        self.assertEqual(self.tick(200), ["#476 check failed: %s" % URL])
        self.assertEqual([m for m in (260, 380, 620, 860) if self.tick(m)], [260])

    def test_a_draft_that_was_reviewed_once_is_reported_without_a_limit(self):
        self.led.set_pr(476, ever_reviewed=True)  # what `pr_ready.py reviewed` leaves after a rework
        self.tick()
        self.assertEqual([m for m in self.LATER if self.tick(m)], [60, 180, 420, 660, 900, 5000])

    def held_by_477(self, **fields):
        self.reviewed(held_by=477)
        self.led.set_pr(477, reviewed=SHA, head=SHA, head_since=0)
        self.gh.prs[477] = node(477, **{"draft": False, **fields})

    def test_a_pr_held_by_a_pr_that_waits_for_the_user_never_stalls(self):
        self.held_by_477()
        self.assertEqual([self.tick(m) for m in (0, 60, 300, 600)], [[]] * 4)
        self.gh.prs[477] = node(477, draft=False, mergeable="UNKNOWN")
        self.assertEqual(self.tick(601), [])  # one pass of UNKNOWN is not an old stall
        self.gh.prs[477] = node(477, draft=False)
        self.assertEqual(self.tick(602), [])
        self.gh.prs[477] = node(477, draft=False, checks="PENDING")
        self.assertEqual([self.tick(m) for m in (603, 661)], [[], []])
        self.assertIn("#476 is stalled: held by #477", self.tick(662)[0])

    def test_a_pr_held_by_a_pr_that_is_not_ready_stalls(self):
        self.held_by_477(checks="PENDING")
        self.tick()
        self.assertIn("#476 is stalled: held by #477 for 1h: %s" % URL, self.tick(60))

    def test_a_pr_at_the_end_of_a_chain_of_holds_waits_for_the_user_too(self):
        self.held_by_477()
        self.led.set_pr(475, reviewed=SHA, head=SHA, head_since=0, held_by=476)
        self.gh.prs[475] = node(475)
        self.assertEqual([self.tick(m) for m in (0, 60, 300, 600)], [[]] * 4)
        self.gh.prs[477] = node(477, draft=False, checks="PENDING")
        self.tick(601)
        self.assertEqual(len(self.tick(662)), 3)

    def test_unknown_on_the_first_poll_of_a_session_is_no_stall(self):
        self.held_by_477()
        for minute in (0, 300):
            self.st = {"cwd": self.repo}
            self.assertEqual(self.tick(minute), [])
        self.st = {"cwd": self.repo}
        self.gh.prs[477] = node(477, draft=False, mergeable="UNKNOWN")
        self.assertEqual(self.tick(600), [])
        self.gh.prs[477] = node(477, draft=False)
        self.assertEqual([self.tick(601), self.tick(700)], [[], []])

    def test_unknown_at_the_end_of_a_chain_on_the_first_poll_is_no_stall(self):
        self.held_by_477()
        self.led.set_pr(475, reviewed=SHA, head=SHA, head_since=0, held_by=476)
        self.gh.prs[475] = node(475)
        self.tick()
        self.st = {"cwd": self.repo}
        self.gh.prs[477] = node(477, draft=False, mergeable="UNKNOWN")
        self.assertEqual(self.tick(600), [])

    def test_unknown_on_the_first_poll_does_not_hide_a_stall_that_is_sure(self):
        self.tick()
        self.st = {"cwd": self.repo}
        self.gh.prs[476] = node(476, mergeable="UNKNOWN")
        self.assertIn("needs review", self.tick(600)[0])

    def test_an_old_checks_running_with_unknown_on_the_first_poll_is_no_stall(self):
        self.quiet_pr()
        self.led.set_pr(476, blocker="checks running", since=0)
        self.gh.prs[476] = node(476, draft=False, mergeable="UNKNOWN")
        self.assertEqual(self.tick(), [])
        self.assertIn("checks running", self.tick(60)[0])  # it lasts, so it is said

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

    def test_the_clock_survives_an_unknown_pass_that_two_sessions_see(self):
        self.stuck_draft()
        other = {"cwd": self.repo}
        for minute, mergeable in ((30, "UNKNOWN"), (31, "MERGEABLE")):
            self.gh.prs[476] = node(476, mergeable=mergeable)
            self.assertEqual(self.tick(minute), [])
            with mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(watchdog.tick(other, 100000 + minute * 60 + 30), [])
        self.assertEqual(self.tick(60), [self.STUCK])

    def test_the_stuck_draft_clock_starts_at_the_first_failed_attempt(self):
        self.reviewed(blocker="ready", since=100000 - 7200)  # ready long before anyone tried
        self.gh.fail.add("ready")
        self.assertEqual([self.tick(), self.tick(59)], [[], []])
        other = {"cwd": self.repo}  # a session that starts later shares the clock
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(watchdog.tick(other, 100000 + 60 * 60), [self.STUCK])

    def test_gh_pr_ready_is_blamed_only_when_it_ran(self):
        self.reviewed()
        self.gh.fail.add("number")  # the read before the call fails, so there is no call
        self.tick()
        lines = self.tick(60)
        self.assertEqual(lines, ["#476 is ready but still a draft: it could not be marked ready. %s "
                                 "(last error: number boom)" % URL])
        self.assertEqual(self.gh.writes(), [])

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
        self.assertNotIn("promote_failed", self.led.pr(476))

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

    def test_a_missing_pr_that_stays_open_is_read_less_and_less(self):
        self.led.set_pr(476, reviewed=SHA)
        self.gh.others.add(476)  # of another author
        self.gh.fail.add("number")
        reads = []
        for minute in range(0, 200):
            if minute == 100:
                self.gh.fail.clear()
            self.gh.calls.clear()
            self.tick(minute)
            if any("pullRequest(number" in a for c in self.gh.calls for a in c):
                reads.append(minute)
        self.assertEqual(reads, [0, 1, 3, 7, 15, 31, 61, 91, 121, 151, 181])
        self.gh.prs[476] = node(476, state="MERGED")
        self.assertEqual([len(self.tick(m)) for m in (200, 211, 212)], [0, 1, 0])

    def test_the_other_repos_of_a_session_keep_their_state(self):
        self.quiet_pr()
        self.tick()
        self.st = watchdog.for_repo(self.st, "/other")
        self.assertEqual({k: v for k, v in self.st.items() if k != "others"}, {"cwd": "/other"})
        self.st = watchdog.for_repo(self.st, "/third")
        self.st = watchdog.for_repo(self.st, self.repo)
        self.assertEqual(sorted(self.st["others"]), ["/other", "/third"])
        self.gh.prs[476] = node(476, draft=False, checks="FAILURE")
        self.assertEqual(self.tick(1), ["#476 check failed: %s" % URL])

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

    def test_a_pr_that_is_bad_when_first_seen_wakes_once(self):
        self.quiet_pr()
        self.tick()
        url = URL.replace("476", "477")
        self.gh.prs[477] = node(477, checks="FAILURE", mergeable="CONFLICTING")
        self.assertEqual(self.tick(1), ["#477 has a merge conflict: %s" % url, "#477 check failed: %s" % url])
        self.assertEqual([self.tick(2), self.tick(20)], [[], []])
        self.gh.prs[477] = node(477, checks="PENDING")
        self.assertEqual(self.tick(30), [])
        self.gh.prs[477] = node(477, checks="FAILURE")
        self.assertEqual(self.tick(31), ["#477 check failed: %s" % url])  # another failure of the same head

    def test_the_first_poll_of_a_session_is_quiet_also_when_it_finds_no_pr(self):
        bad = self.gh.prs.pop(476)
        self.assertEqual(self.tick(), [])
        bad.update(node(476, checks="ERROR"))
        self.gh.prs[476] = bad
        other = {"cwd": self.repo}
        self.assertEqual(watchdog.tick(other, 100000), [])  # its first poll
        self.assertEqual(self.tick(1), ["#476 check failed: %s" % URL])

    def test_a_conflict_that_was_unknown_on_the_first_poll_is_not_new(self):
        for bad in ("UNKNOWN", "UNKNOWN", "CONFLICTING"):
            self.gh.prs[476] = node(476, mergeable=bad)
            self.assertEqual(self.tick(), [], bad)
        self.gh.prs[476] = node(476)
        self.tick(1)
        self.gh.prs[476] = node(476, mergeable="CONFLICTING")
        self.assertEqual(self.tick(2), ["#476 has a merge conflict: %s" % URL])

    def test_a_conflict_of_a_new_pr_wakes_also_when_it_was_unknown_at_first(self):
        self.quiet_pr()
        self.tick()
        for minute in (1, 2):
            self.gh.prs[477] = node(477, mergeable="UNKNOWN")
            self.assertEqual(self.tick(minute), [])
        self.gh.prs[477] = node(477, mergeable="CONFLICTING")
        self.assertEqual(self.tick(3), ["#477 has a merge conflict: %s" % URL.replace("476", "477")])

    def test_a_healthy_pr_is_no_news_when_first_seen(self):
        self.quiet_pr()
        self.tick()
        self.gh.prs[477] = activity(node(477), comments=2, reviews=1)
        self.assertEqual(self.tick(1), [])

    def test_push_green_and_ready_for_review_do_not_wake(self):
        self.gh.prs[476] = node(476, checks="PENDING")
        self.tick()
        self.gh.prs[476] = node(476, draft=False, sha="b" * 40)
        self.assertEqual(self.tick(1), [])

    def threads_are(self, *threads, **counts):
        """GitHub now has these threads and these comment and review counts."""
        self.gh.threads = list(threads)
        unresolved = sum(1 for t in threads if not t["isResolved"])
        self.gh.prs[476] = activity(node(476, draft=False), threads=unresolved, **counts)

    def test_own_comment_review_and_thread_stay_quiet(self):
        self.quiet_pr()
        self.tick()
        self.threads_are(thread("T1", True), comments=1, reviews=1, mine=True)
        self.assertEqual(self.tick(1), [])
        self.threads_are(thread("T1", True, reply=2), comments=1, reviews=2, mine=True)
        self.assertEqual(self.tick(2), [])

    def test_others_comment_review_and_thread_wake(self):
        self.quiet_pr()
        self.tick()
        self.threads_are(comments=1)
        self.assertEqual(self.tick(1), ["#476 new comment: %s" % URL])
        self.threads_are(comments=1, reviews=1)
        self.assertEqual(self.tick(2), ["#476 new review: %s" % URL])
        self.threads_are(thread("T1", False), comments=1, reviews=1)
        self.assertEqual(self.tick(3), ["#476 new unresolved thread: %s" % URL])

    def test_anothers_new_thread_wakes_although_the_viewer_replied_elsewhere(self):
        self.quiet_pr()
        self.threads_are(thread("T1", False), reviews=1)
        self.tick()
        self.threads_are(thread("T1", True, reply=2), thread("T2", False), reviews=3, mine=True)
        self.assertEqual(self.tick(1), ["#476 new unresolved thread: %s" % URL])
        self.assertEqual(self.tick(2), [])

    def test_anothers_reply_in_an_old_thread_wakes_although_the_viewer_wrote_last(self):
        self.quiet_pr()
        self.threads_are(thread("T1", True), thread("T2", True), reviews=2, mine=True)
        self.tick()
        self.threads_are(thread("T1", False, reply=2), thread("T2", True, reply=2), reviews=4, mine=True)
        self.assertEqual(self.tick(1), ["#476 new reply in an unresolved thread: %s" % URL])

    def test_an_old_thread_that_is_unresolved_again_is_no_new_thread(self):
        self.quiet_pr()
        self.threads_are(thread("T1", False, resolved=True), reviews=1)
        self.gh.prs[476]["reviewThreads"] = {"nodes": [{"isResolved": True}]}
        self.tick()
        self.threads_are(thread("T1", False), reviews=1)
        self.assertEqual(self.tick(1), [])
        self.threads_are(thread("T1", False), thread("T2", False), reviews=2)
        self.assertEqual(self.tick(2), ["#476 new review: %s" % URL])

    def test_unreadable_threads_are_not_taken_as_quiet(self):
        self.quiet_pr()
        self.tick()
        self.threads_are(thread("T1", False), reviews=1, mine=True)
        with mock.patch.object(watchdog.pr_watch, "thread_heads", side_effect=RuntimeError("boom")):
            self.assertEqual(self.tick(1), ["#476 new unresolved thread: %s" % URL])

    def test_a_second_comment_within_the_hour_wakes(self):
        self.quiet_pr()
        self.tick()
        woke = []
        for minute, count in ((1, 1), (20, 2), (40, 3), (50, 3)):
            self.threads_are(comments=count)
            woke.append(bool(self.tick(minute)))
        self.assertEqual(woke, [True, True, True, False])

    def test_a_second_failure_and_conflict_within_the_hour_wake(self):
        self.quiet_pr()
        self.tick()
        for kind, bad, good, line in (("checks", "FAILURE", "PENDING", "#476 check failed: %s"),
                                      ("mergeable", "CONFLICTING", "MERGEABLE", "#476 has a merge conflict: %s")):
            woke = []
            for minute, value in ((1, bad), (10, good), (20, bad), (30, bad)):
                self.gh.prs[476] = node(476, draft=False, **{kind: value})
                woke.append(self.tick(minute))
            again = [] if good == "PENDING" else [self.AGAIN]
            self.assertEqual(woke, [[line % URL], again, [line % URL], []], kind)

    AGAIN = "#476 is ready to merge again: %s" % URL

    def test_a_repaired_pr_is_news_once_and_gets_its_label_back(self):
        for bad in ({"mergeable": "CONFLICTING"}, {"checks": "FAILURE"}):
            self.reviewed(risk=RISK)
            self.gh.prs[476] = node(476, draft=False)
            self.st = {"cwd": self.repo}
            self.assertEqual(self.tick(0), [])
            self.gh.prs[476] = node(476, draft=False, labels=("step: fixing review",), **bad)
            self.assertEqual(len(self.tick(1)), 1)
            self.assertEqual(self.tick(2), [])
            self.st = {"cwd": self.repo}  # a restart that lost its state
            self.assertEqual(self.tick(3), [])
            self.gh.prs[476] = node(476, draft=False, labels=("step: fixing review",))
            self.gh.calls.clear()
            self.assertEqual(self.tick(4), [self.AGAIN + ". Risk: " + RISK], bad)
            self.assertEqual(self.gh.writes(), [["pr", "edit", "476", "-R", "acme/widgets", "--add-label",
                                                 "ready for review", "--remove-label", "step: fixing review"]])
            self.assertEqual([self.tick(5), self.tick(300)], [[], []])
            self.st = {"cwd": self.repo}
            self.assertEqual([self.tick(301), self.tick(302)], [[], []])

    def test_a_repair_with_a_new_head_waits_for_its_checks(self):
        self.quiet_pr()
        self.tick()
        self.gh.prs[476] = node(476, draft=False, mergeable="CONFLICTING")
        self.assertTrue(self.tick(1))
        with mock.patch.object(watchdog.pr_ready, "_fetch_for_review", return_value=True), \
                mock.patch.object(watchdog.pr_ready, "review_covers", return_value=True):
            woke = []
            for minute, fields in ((2, {"mergeable": "UNKNOWN"}), (3, {"checks": "PENDING"}), (4, {}), (5, {})):
                self.gh.prs[476] = node(476, draft=False, sha="b" * 40, **fields)
                woke.append(self.tick(minute))
        self.assertEqual(woke, [[], [], [self.AGAIN], []])

    def test_a_push_whose_checks_only_run_again_is_no_news(self):
        self.quiet_pr()
        self.tick()
        with mock.patch.object(watchdog.pr_ready, "_fetch_for_review", return_value=True), \
                mock.patch.object(watchdog.pr_ready, "review_covers", return_value=True):
            for minute, checks in ((1, "PENDING"), (2, "PENDING"), (5, "SUCCESS"), (6, "SUCCESS")):
                self.gh.prs[476] = node(476, draft=False, sha="b" * 40, checks=checks)
                self.assertEqual(self.tick(minute), [], minute)
        self.assertEqual(self.gh.writes(), [])

    def test_checks_that_were_reported_as_stalled_are_news_when_they_pass(self):
        self.quiet_pr()
        self.gh.prs[476] = node(476, draft=False, checks="PENDING")
        self.tick()
        self.assertIn("checks running", self.tick(60)[0])
        self.gh.prs[476] = node(476, draft=False)
        self.assertEqual(self.tick(61), [self.AGAIN])

    def test_a_failed_read_of_a_ready_pr_is_no_news(self):
        self.quiet_pr()
        self.tick()
        self.gh.fail.add("search")
        self.assertEqual(self.tick(1), [])
        self.gh.fail.clear()
        with mock.patch.object(watchdog.pr_ready, "_fetch_for_review", return_value=False), \
                mock.patch.object(watchdog.pr_ready, "review_covers", return_value=False):
            self.gh.prs[476] = node(476, draft=False, sha="b" * 40)
            self.assertEqual(self.tick(2), [])
        self.gh.prs[476] = node(476, draft=False)
        self.assertEqual([self.tick(3), self.tick(10)], [[], []])

    def test_a_put_back_pr_stays_draft_after_a_push(self):
        self.reviewed()
        self.assertTrue(self.tick())
        self.gh.prs[476] = node(476, draft=False)
        self.tick(1)
        self.gh.prs[476] = node(476)
        self.assertIn("back in draft", self.tick(10)[0])
        self.gh.calls.clear()
        self.gh.prs[476] = node(476, sha="b" * 40)
        with mock.patch.object(watchdog.pr_ready, "_fetch_for_review", return_value=True), \
                mock.patch.object(watchdog.pr_ready, "review_covers", return_value=True):
            self.assertEqual([self.tick(m) for m in (11, 14, 80, 600)], [[]] * 4)
        self.assertEqual(self.gh.writes(), [])

    def search_misses(self, minute, unreadable=False):
        """One poll whose search answer lacks every PR."""
        self.gh.others.add(476)
        if unreadable:
            self.gh.fail.add("number")
        try:
            return self.tick(minute)
        finally:
            self.gh.others.clear()
            self.gh.fail.discard("number")

    def test_a_pr_missing_from_one_search_keeps_its_stall_clock(self):
        for unreadable in (False, True):
            self.st = {"cwd": self.repo}
            self.led.set_pr(476, blocker=None)
            self.tick()
            self.assertTrue(self.tick(60))
            self.assertEqual(self.search_misses(125, unreadable), [], unreadable)
            self.assertEqual([self.tick(126), self.tick(179)], [[], []], unreadable)
            self.assertTrue(self.tick(180), unreadable)

    def test_news_around_a_search_that_misses_the_pr_is_reported(self):
        for unreadable, comments in ((False, 1), (True, 2)):
            self.quiet_pr()
            self.tick(comments * 10)
            self.assertEqual(self.search_misses(comments * 10 + 1, unreadable), [])
            self.threads_are(comments=comments)
            self.assertEqual(self.tick(comments * 10 + 2), ["#476 new comment: %s" % URL], unreadable)

    def test_a_tracked_pr_of_another_author_is_never_promoted(self):
        self.reviewed()
        self.gh.others.add(476)  # not in the user's search, never seen there
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.gh.writes(), [])

    def test_draft_again_at_the_promoted_head_is_told_once(self):
        self.reviewed()
        self.assertTrue(self.tick())
        self.assertEqual(len(self.gh.writes()), 2)  # ready, label
        self.assertEqual(self.tick(1), [])  # GitHub can answer late, so one draft answer says nothing yet
        lines = self.tick(2)  # the stub still says draft: someone put it back
        self.assertEqual(len(lines), 1)
        self.assertIn("#476 is back in draft", lines[0])
        self.assertIn(URL, lines[0])
        other = {"cwd": self.repo}
        self.assertEqual(watchdog.tick(other, 100000 + 600), [])  # another session does not say it again
        # Someone chose the draft state: it does not stall as a stuck promotion.
        self.assertEqual([self.tick(m) for m in (3, 60, 180, 600)], [[]] * 4)
        self.assertEqual(len(self.gh.writes()), 2)

    def test_ready_and_put_back_are_said_again_after_a_new_review_of_the_same_head(self):
        ready = ["#476 is ready to merge: %s" % URL]

        def put_back(draft):
            self.gh.prs[476] = node(476, draft=draft)

        def review_again():
            self.led.set_pr(476, promoted=None, told_draft=None)  # what `pr_ready.py reviewed` clears

        self.reviewed()
        self.assertEqual(self.tick(0), ready)
        put_back(False)
        self.tick(1)
        put_back(True)
        self.assertIn("back in draft", self.tick(10)[0])
        review_again()
        self.assertEqual(self.tick(20), ready)
        put_back(False)
        self.tick(21)
        put_back(True)
        self.assertIn("back in draft", self.tick(30)[0])
        self.st = {"cwd": self.repo}  # a lost state says nothing again: the ledger remembers
        self.assertEqual([self.tick(31), self.tick(32)], [[], []])
        review_again()
        self.assertEqual(self.tick(33), ready)
        put_back(False)
        self.st = {"cwd": self.repo}
        self.assertEqual([self.tick(34), self.tick(35)], [[], []])

    def test_the_stuck_draft_clock_restarts_after_the_pr_was_not_ready(self):
        self.stuck_draft()
        for minute in (1, 100, 200):
            self.gh.prs[476] = node(476, checks="PENDING")
            self.tick(minute)
        self.gh.prs[476] = node(476)
        self.assertEqual([self.tick(201), self.tick(260)], [[], []])
        self.assertEqual(self.tick(261), [self.STUCK])

    def test_a_stale_stall_entry_does_not_outlive_its_failed_attempt(self):
        self.stuck_draft()
        self.led.set_pr(476, promote_failed=None)  # another session saw it not ready, then failed again
        self.assertEqual(self.tick(200), [])
        self.assertEqual(self.tick(260), [self.STUCK])

    def test_a_new_thread_wakes_once_when_its_first_read_failed(self):
        self.quiet_pr()
        self.tick()
        self.threads_are(thread("T1", False), reviews=1)
        with mock.patch.object(watchdog.pr_watch, "thread_heads", side_effect=RuntimeError("boom")):
            self.assertEqual(self.tick(1), ["#476 new review: %s" % URL])
            self.assertEqual(self.tick(2), [])
        self.assertEqual([self.tick(3), self.tick(4)], [[], []])
        self.threads_are(thread("T1", False, reply=2), reviews=2, mine=True)  # later news still counts
        self.assertEqual(self.tick(5), ["#476 new reply in an unresolved thread: %s" % URL])

    def test_a_reply_that_the_counts_did_not_report_is_reported_on_the_retry(self):
        self.quiet_pr()
        self.threads_are(thread("T1", True), reviews=1, mine=True)
        self.tick()
        self.threads_are(thread("T1", False, reply=2), reviews=2, mine=True)
        with mock.patch.object(watchdog.pr_watch, "thread_heads", side_effect=RuntimeError("boom")):
            self.assertEqual(self.tick(1), [])
        self.assertEqual(self.tick(2), ["#476 new reply in an unresolved thread: %s" % URL])

    def test_a_comment_does_not_hide_a_reply_whose_first_read_failed(self):
        self.quiet_pr()
        self.threads_are(thread("T1", True), reviews=1, mine=True)
        self.tick()
        self.threads_are(thread("T1", False, reply=2), reviews=2, mine=True)
        self.gh.prs[476]["comments"] = {"totalCount": 1, "nodes": [{"viewerDidAuthor": False}]}
        with mock.patch.object(watchdog.pr_watch, "thread_heads", side_effect=RuntimeError("boom")):
            self.assertEqual(self.tick(1), ["#476 new comment: %s" % URL])
        self.assertEqual([self.tick(2), self.tick(3)],
                         [["#476 new reply in an unresolved thread: %s" % URL], []])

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

    def test_an_error_keeps_the_news_found_before_it(self):
        self.quiet_pr()
        self.tick()
        self.gh.prs[476] = node(476, state="MERGED")
        with mock.patch.object(Ledger, "open_items", side_effect=RuntimeError("could not lock")):
            self.assertEqual(self.tick(1), ["#476 merged. Follow the deploy, then close its task (L-1)."])
        self.assertEqual(self.tick(2), [])

    def test_errors_are_quiet_until_the_tenth_in_a_row(self):
        self.quiet_pr()
        broken = mock.patch.object(Ledger, "open_items", side_effect=RuntimeError("could not lock"))
        with broken:
            lines = [self.tick(m) for m in range(30)]
        self.assertEqual([bool(x) for x in lines], [False] * 9 + [True] + [False] * 20)
        self.assertIn("10 polls in a row", lines[9][0])
        self.assertIn("could not lock", lines[9][0])
        self.assertEqual(self.tick(30), [])  # recovered
        with broken:
            self.assertEqual([bool(self.tick(m)) for m in range(31, 41)], [False] * 9 + [True])

    def test_no_sweep_on_a_tick_with_news(self):
        self.reviewed()
        self.assertTrue(self.tick())
        self.assertEqual(self.sweep.call_count, 0)
        self.gh.prs[476] = node(476, draft=False)
        self.tick(1)
        self.assertEqual(self.sweep.call_count, 1)

    def test_a_poll_another_session_holds_is_skipped(self):
        self.reviewed()
        with orch_state.file_lock(watchdog.repo_path(self.repo, "lock"), 0) as locked:
            self.assertTrue(locked)
            self.assertEqual(self.tick(), [])
        self.assertEqual(self.gh.calls, [])
        self.assertTrue(self.tick(1))

    def test_sweep_runs_once_an_hour_per_repo(self):
        self.quiet_pr()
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
        with mock.patch.object(watchdog.subprocess, "Popen", side_effect=OSError("boom")) as popen:
            watchdog.run_sweep("/tmp", None)
        args = popen.call_args[0][0]
        self.assertEqual(args[-6:], ["--stale", "1", "--apply", "--quiet", "--budget", "60"])
        self.assertTrue(args[2].endswith("worktree_sweep.py"))

    def test_stops_waiting_when_claude_is_gone_and_never_stops_the_sweep(self):
        with mock.patch.object(watchdog.subprocess, "Popen") as popen, \
                mock.patch.object(watchdog, "_alive", side_effect=[True, True, False]):
            popen.return_value.poll.return_value = None  # still removing
            watchdog.run_sweep("/tmp", 4242)
        self.assertTrue(popen.call_args[1]["start_new_session"])
        process = popen.return_value
        self.assertEqual((process.kill.call_count, process.terminate.call_count), (0, 0))


class SweepForReal(unittest.TestCase):
    def test_the_call_removes_an_idle_agent_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(os.path.realpath(tmp), "repo")
            old = time.time() - 3 * 86400
            env = dict(os.environ, GIT_COMMITTER_DATE="@%d +0000" % old, GIT_AUTHOR_DATE="@%d +0000" % old)

            def git(*args):
                return subprocess.run(["git", "-C", repo, "-c", "user.name=T", "-c", "user.email=t@example.com",
                                       *args], check=True, capture_output=True, text=True, env=env).stdout

            subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
            git("commit", "-q", "--allow-empty", "-m", "base")
            tree = os.path.join(repo, ".claude", "worktrees", "agent-a1")
            git("worktree", "add", "-q", "--detach", tree)
            gitdir = subprocess.run(["git", "-C", tree, "rev-parse", "--absolute-git-dir"], check=True,
                                    capture_output=True, text=True).stdout.strip()
            os.utime(os.path.join(gitdir, "commondir"), (old, old))
            with mock.patch.dict(os.environ, {"ORCHESTRATOR_STATE_DIR": os.path.join(tmp, "state")}):
                watchdog.run_sweep(repo, None)
            self.assertFalse(os.path.exists(tree))


class HookCommand(unittest.TestCase):
    """Every command of hooks.json. Python exits 2 for a missing file, and 2 blocks a tool call or a stop."""

    def setUp(self):
        with open(os.path.join(HERE, "hooks.json")) as f:
            self.hooks = [h for groups in json.load(f)["hooks"].values() for group in groups for h in group["hooks"]]

    def run_command(self, hook, root):
        return subprocess.run(["/bin/sh", "-c", hook["command"]], input="{}", capture_output=True, text=True,
                              env=dict(os.environ, CLAUDE_PLUGIN_ROOT=root), timeout=20)

    def test_a_missing_script_does_not_block(self):
        with tempfile.TemporaryDirectory() as gone:
            for hook in self.hooks:
                with self.subTest(command=hook["command"]):
                    out = self.run_command(hook, os.path.join(gone, "removed by an update"))
                    self.assertEqual((out.returncode, out.stdout, out.stderr), (0, "", ""))

    def test_a_present_script_keeps_its_arguments_stdin_and_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "with space")
            os.makedirs(os.path.join(root, "hooks"))
            for name in os.listdir(HERE):
                if name.endswith(".py"):
                    with open(os.path.join(root, "hooks", name), "w") as f:
                        f.write("import os, sys\nprint(os.path.basename(sys.argv[0]), *sys.argv[1:])\n"
                                "sys.stderr.write(sys.stdin.read())\nsys.exit(2)\n")
            ran = []
            for hook in self.hooks:
                with self.subTest(command=hook["command"]):
                    out = self.run_command(hook, root)
                    self.assertEqual((out.returncode, out.stderr), (2, "{}"))
                    ran.append(out.stdout.strip())
        self.assertEqual(sorted(ran), ["agent_guard.py", "due_gate.py"] + ["question_ledger.py"] * 3
                         + ["report_check.py", "watchdog.py", "worker_limits.py", "worker_limits.py",
                            "worker_limits.py --pre"])

    def test_the_time_limit_matches_the_script(self):
        (hook,) = [h for h in self.hooks if "watchdog.py" in h["command"]]
        self.assertEqual((hook["timeout"], hook["asyncRewake"]), (watchdog.HOOK_TIMEOUT, True))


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

    def test_does_nothing_for_a_remote_that_is_not_github(self):
        open(self.down, "w").close()  # gh knows no such host, so every poll would fail
        for url in ("https://gitlab.com/acme/widgets.git", "git@bitbucket.org:acme/widgets.git", "../origin.git"):
            git(self.repo, "remote", "set-url", "origin", url)
            self.assertEqual(self.quiet_exit(self.start()), "", url)
        self.assertFalse(os.path.exists(self.lock))

    def test_every_form_of_a_github_remote_counts(self):
        for url in ("https://github.com/acme/widgets.git", "git@github.com:acme/widgets.git",
                    "ssh://git@github.com/acme/widgets", "git@github.com-work:acme/widgets.git"):
            git(self.repo, "remote", "set-url", "origin", url)
            self.assertTrue(watchdog.on_github(self.repo), url)

    def test_a_session_that_comes_back_to_a_repo_finds_its_state(self):
        path = os.path.join(self.state_dir, "watchdog", "s1.json")
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            json.dump({"cwd": "/other", "snapshot": {}, "others": {self.repo: {"cwd": self.repo, "failures": 3}}}, f)
        open(self.down, "w").close()
        p = self.start()
        self.assertEqual(p.wait(timeout=10), 2)  # the tenth failure after three
        with open(path) as f:
            state = json.load(f)
        self.assertEqual((state["cwd"], state["failures"], list(state["others"])), (self.repo, 10, ["/other"]))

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

    def hook_command(self):
        with open(os.path.join(HERE, "hooks.json")) as f:
            (hook,) = [h for g in json.load(f)["hooks"]["Stop"] for h in g["hooks"] if "watchdog" in h["command"]]
        self.env["CLAUDE_PLUGIN_ROOT"] = os.path.dirname(HERE)
        return ["/bin/sh", "-c", hook["command"]]

    def test_exits_when_the_parent_dies_under_the_hook_command(self):
        parent = self.fake_claude(self.hook_command())
        self.assertTrue(self.until(self.held))
        parent.kill()
        parent.wait()
        self.assertTrue(self.until(lambda: not self.held()))

    def test_says_so_before_the_hook_time_limit_also_after_a_recycle(self):
        self.env.update(ORCHESTRATOR_WATCHDOG_RECYCLE="0.3", ORCHESTRATOR_WATCHDOG_LIMIT="2")
        began = time.monotonic()
        p = self.start()
        self.assertEqual(p.wait(timeout=10), 2)
        self.assertGreaterEqual(time.monotonic() - began, 2)
        err = p.stderr.read().strip().splitlines()
        self.assertEqual(len(err), 1, err)
        self.assertIn("time limit", err[0])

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
