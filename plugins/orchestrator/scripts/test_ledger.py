"""Tests for ledger.py. Run with `python3 -m unittest` in this folder."""

import contextlib
import glob
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ledger  # noqa: E402
import orch_state  # noqa: E402
from ledger import Ledger  # noqa: E402

SCRIPT = os.path.join(HERE, "ledger.py")


def git(folder, *args):
    subprocess.run(["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        env = mock.patch.dict(os.environ, {"ORCHESTRATOR_STATE_DIR": os.path.join(self.root, "state")})
        env.start()
        self.addCleanup(env.stop)
        self.repo = os.path.join(self.root, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q")
        self.led = Ledger(self.repo)
        self.path = os.path.join(self.root, "state", "ledger", self.repo.replace("/", "-") + ".json")

    def write_file(self, text):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as f:
            f.write(text)


class Items(Base):
    def test_new_item_has_every_field_and_ids_share_one_counter(self):
        q = self.led.add("question", "Merge #12?", options=("yes", "no"), ref="#12", now=5)
        self.assertEqual(q, {"id": "Q-1", "kind": "question", "text": "Merge #12?", "options": ["yes", "no"],
                             "status": "open", "answer": None, "ref": "#12", "created": 5, "last_asked": 5,
                             "asked": 1})
        ids = [self.led.add(k, "x")["id"] for k in ("request", "decision", "landing")]
        self.assertEqual(ids, ["R-2", "D-3", "L-4"])
        with open(self.path) as f:
            data = json.load(f)
        self.assertEqual((data["next"], sorted(data["items"]), data["prs"]), (5, ["D-3", "L-4", "Q-1", "R-2"], {}))

    def test_same_open_question_is_one_item(self):
        a = self.led.add("question", "Merge  #12?", now=0)
        b = self.led.add("question", "merge #12?", now=50)
        self.assertEqual((a["id"], b["asked"], b["last_asked"]), (b["id"], 2, 50))

    def test_other_kind_or_closed_item_is_not_merged(self):
        a = self.led.add("question", "Add dark mode")
        self.assertNotEqual(self.led.add("request", "Add dark mode")["id"], a["id"])
        self.led.resolve(a["id"], "dropped")
        self.assertNotEqual(self.led.add("question", "Add dark mode")["id"], a["id"])

    def test_question_with_the_text_of_an_open_request_is_that_request(self):
        r = self.led.add("request", "Add dark mode", now=0)
        q = self.led.add("question", "add  dark mode", options=("Drop it",), now=50)
        self.assertEqual((q["id"], q["kind"], q["asked"], q["last_asked"], q["options"]),
                         (r["id"], "request", 2, 50, ["Drop it"]))
        self.assertEqual(self.led.open_item("question", "Add dark mode"), q)
        self.led.add("landing", "PR 7", now=0)
        self.assertEqual(self.led.add("question", "PR 7")["id"], "Q-3")

    def test_answer_becomes_a_findable_decision(self):
        q = self.led.add("question", "Which isolation for the CI runners?")
        self.led.resolve(q["id"], "answered", answer="Shelve it")
        self.assertEqual(self.led.open_items(), [])
        found = self.led.find(["ci", "isolation"])
        self.assertEqual(found[0]["answer"], "Shelve it")
        self.assertEqual((found[0]["kind"], found[0]["status"], found[0]["text"]),
                         ("decision", "done", q["text"]))

    def test_clear_pr_removes_a_field_only_when_it_still_has_that_value(self):
        self.led.set_pr(12, held_by="Q-9", reviewed="abc")
        self.led.clear_pr(12, "held_by", 476)
        self.assertEqual(self.led.pr(12), {"held_by": "Q-9", "reviewed": "abc"})
        self.led.clear_pr(12, "held_by", "Q-9")
        self.assertEqual(self.led.pr(12), {"reviewed": "abc"})

    def test_answering_twice_keeps_one_decision(self):
        q = self.led.add("question", "Which isolation?")
        self.led.resolve(q["id"], "answered", answer="Shelve it")
        self.led.resolve(q["id"], "answered", answer="Shelve it")
        self.assertEqual([i["kind"] for i in self.led.find(["isolation"])], ["decision", "question"])

    def test_resolve_sets_ref_and_adds_no_decision_for_a_request(self):
        r = self.led.add("request", "Add dark mode")
        done = self.led.resolve(r["id"], "filed", ref="#7")
        self.assertEqual((done["status"], done["ref"]), ("filed", "#7"))
        self.assertEqual(len(self.led.find([])), 1)

    def test_find_needs_every_word_in_text_or_answer_newest_first(self):
        self.led.add("request", "Cache the CI runners", now=1)
        self.led.add("request", "Cache images", now=2)
        self.led.add("request", "CI cache cleanup", now=3)
        self.assertEqual([i["text"] for i in self.led.find(["cache", "CI"])],
                         ["CI cache cleanup", "Cache the CI runners"])

    def test_bad_values_and_unknown_id(self):
        with self.assertRaises(ValueError):
            self.led.add("task", "x")
        q = self.led.add("question", "x")
        with self.assertRaises(ValueError):
            self.led.resolve(q["id"], "closed")
        with self.assertRaises(KeyError):
            self.led.resolve("Q-99", "done")
        self.assertEqual(self.led.open_items(), [q])

    def test_answered_question_needs_an_answer(self):
        q = self.led.add("question", "Merge #12?")
        for answer in (None, ""):
            with self.assertRaises(ValueError):
                self.led.resolve(q["id"], "answered", answer=answer)
        self.assertEqual(self.led.find([]), [q])

    def test_same_open_item_takes_new_options_and_ref(self):
        self.led.add("question", "Which?", options=("a",), ref="#1")
        kept = self.led.add("question", "Which?")
        self.assertEqual((kept["options"], kept["ref"]), (["a"], "#1"))
        new = self.led.add("question", "Which?", options=("b", "c"), ref="#2")
        self.assertEqual((new["options"], new["ref"]), (["b", "c"], "#2"))
        self.assertEqual(self.led.open_items(), [new])

    def test_due_after_four_hours(self):
        self.led.add("request", "Add dark mode", now=0)
        self.assertEqual(self.led.due(4 * 3600 - 1), [])
        self.assertEqual(len(self.led.due(4 * 3600)), 1)

    def test_due_skips_decisions_and_closed_items_and_mark_asked_resets(self):
        self.led.add("decision", "Use flock", now=0)
        closed = self.led.add("question", "Old?", now=0)
        self.led.resolve(closed["id"], "dropped")
        ids = [self.led.add(k, "x", now=0)["id"] for k in ("question", "request", "landing")]
        self.assertEqual([i["id"] for i in self.led.due(3600, hours=1)], ids)
        self.led.mark_asked(ids[:2], 3600)
        self.assertEqual([i["id"] for i in self.led.due(3600, hours=1)], ids[2:])


class Prs(Base):
    def test_set_pr_merges_fields_and_none_removes_one(self):
        self.assertEqual(self.led.pr(12), {})
        self.led.set_pr(12, reviewed="abc", risk="one way", head="abc", head_since=10)
        self.led.set_pr(12, risk=None, stall_wait=60)
        self.assertEqual(Ledger(self.repo).pr(12), {"reviewed": "abc", "head": "abc", "head_since": 10,
                                                    "stall_wait": 60})


class Storage(Base):
    def test_worktree_and_main_checkout_share_one_ledger(self):
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "c")
        tree = os.path.join(self.root, "tree")
        git(self.repo, "worktree", "add", "-q", tree)
        self.assertEqual(orch_state.project_slug(tree), self.repo.replace("/", "-"))
        self.assertEqual(Ledger(tree).path, self.path)

    def test_parallel_writers_lose_nothing(self):
        read, start = Ledger._read, threading.Barrier(4)

        def slow_read(led, **kw):
            data = read(led, **kw)
            time.sleep(0.05)  # without the lock, every writer now holds the same old data
            return data

        def write(n):
            start.wait()
            Ledger(self.repo).add("question", "q%d" % n)

        with mock.patch.object(Ledger, "_read", slow_read):
            writers = [threading.Thread(target=write, args=(n,)) for n in range(4)]
            for t in writers:
                t.start()
            for t in writers:
                t.join(30)
        self.assertEqual(len(self.led.open_items()), 4)

    def test_broken_file_is_kept_aside(self):
        for text in ("{", "[]", '{"next": 1}'):
            with self.subTest(text=text):
                self.write_file(text)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.led.add("question", "x")
                self.assertEqual(len(self.led.open_items()), 1)
                kept = glob.glob(self.path + ".broken-*")
                self.assertEqual(len(kept), 1)
                with open(kept[0]) as f:
                    self.assertEqual(f.read(), text)
                os.remove(kept[0])

    def test_reading_a_broken_file_does_not_move_it(self):
        self.write_file("{")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.led.open_items(), [])
        self.assertIn("unreadable", err.getvalue())
        self.assertTrue(os.path.exists(self.path))

    def test_no_lock_raises(self):
        with orch_state.file_lock(self.path + ".lock", 1) as held:
            self.assertTrue(held)
            with mock.patch.object(ledger, "LOCK_TIMEOUT", 0), self.assertRaises(RuntimeError):
                self.led.add("question", "x")
        self.assertFalse(os.path.exists(self.path))


class Cli(Base):
    def run_cli(self, *argv):
        p = subprocess.run([sys.executable, "-I", SCRIPT, *argv], cwd=self.repo, capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def test_add_resolve_list_find(self):
        self.assertEqual(self.run_cli("add", "question", "Merge #12?", "--ref", "#12")[:2],
                         (0, "Q-1 open: Merge #12?\n"))
        self.run_cli("add", "request", "Add dark mode")
        self.assertEqual(self.run_cli("resolve", "Q-1", "answered", "--answer", "After CI")[:2],
                         (0, "Q-1 answered: Merge #12? -> After CI\n"))
        self.assertEqual(self.run_cli("list", "--open")[1], "R-2 open: Add dark mode\n")
        self.assertEqual(len(self.run_cli("list")[1].splitlines()), 3)
        items = json.loads(self.run_cli("list", "--open", "--json")[1])
        self.assertEqual([i["id"] for i in items], ["R-2"])
        self.assertEqual(self.run_cli("find", "merge", "after")[1],
                         "D-3 done: Merge #12? -> After CI\nQ-1 answered: Merge #12? -> After CI\n")

    def test_bad_values_exit_2_with_one_line(self):
        for argv in (("add", "task", "x"), ("resolve", "Q-1", "done"), ("add", "question", "x", "--bogus")):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(*argv)
                self.assertEqual((code, out), (2, ""))
                if "--bogus" not in argv:
                    self.assertEqual(len(err.splitlines()), 1, err)
        self.run_cli("add", "question", "x")
        for argv in (("resolve", "Q-1", "closed"), ("resolve", "Q-1", "answered")):
            code, _, err = self.run_cli(*argv)
            self.assertEqual((code, len(err.splitlines())), (2, 1))
        self.assertEqual(self.run_cli("list")[1], "Q-1 open: x\n")

    def test_a_malformed_item_is_not_an_unknown_id(self):
        self.write_file('{"next": 3, "items": {"Q-1": {"id": "Q-1", "status": "open"}}, "prs": {}}')
        for argv in (("resolve", "Q-1", "done"), ("find", "x")):
            code, _, err = self.run_cli(*argv)
            self.assertEqual((code, len(err.splitlines())), (1, 1), err)
            self.assertNotIn("unknown id", err)
        self.assertIn("unknown id Q-9", self.run_cli("resolve", "Q-9", "done")[2])


if __name__ == "__main__":
    unittest.main()
