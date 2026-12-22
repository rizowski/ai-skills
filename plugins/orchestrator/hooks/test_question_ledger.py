"""Tests for question_ledger.py, due_gate.py and the open items in sweep.sh.

Run: cd plugins/orchestrator/hooks && python3 -m unittest test_question_ledger"""

import json
import os
import subprocess
import time
import unittest

from test_hooks import HERE, SWEEP_SH, Base
from ledger import Ledger

TIMEOUT = ("No response after 60s \u2014 the user may be away from keyboard. Proceed using your best judgment "
           "based on the context so far; you can re-ask this question later if it's still relevant.")
LEAD = "Ask these again with AskUserQuestion, word for word. The answer is saved for you."
LANDING = ('Close each landing with deploy evidence or "no deploy needed", or leave it open while a step of the '
           'user is left.')


class RepoBase(Base):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.state, "repo")
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.led = Ledger(self.repo)
        self.mark()

    def hook(self, script, **payload):
        rc, out = self.run_hook(script, dict({"session_id": "s1", "cwd": self.repo}, **payload))
        self.assertEqual(rc, 0)
        return json.loads(out) if out else None


class Questions(RepoBase):
    def ask(self, event, questions, **extra):
        self.asked = list(questions)
        tool_input = {"questions": [{"question": q, "options": [{"label": "yes"}, {"label": "no"}]}
                                    for q in questions]}
        return self.hook("question_ledger.py", hook_event_name=event, tool_name="AskUserQuestion",
                         tool_input=tool_input, **extra)

    def pre(self, *questions, **extra):
        return self.ask("PreToolUse", questions, **extra)

    def post(self, response, **extra):
        return self.ask("PostToolUse", self.asked, tool_response=response, **extra)

    def open(self):
        return self.led.open_items()

    def answers(self):
        return {i["text"]: i["answer"] for i in self.led.find([]) if i["kind"] == "decision"}

    def test_pre_saves_each_question_with_its_options(self):
        self.assertIsNone(self.pre("A?", "B?"))
        self.assertEqual([(i["kind"], i["text"], i["options"]) for i in self.open()],
                         [("question", "A?", ["yes", "no"]), ("question", "B?", ["yes", "no"])])

    def test_timeout_leaves_it_open(self):
        self.pre("Merge order?")
        out = self.post(TIMEOUT)
        self.assertEqual(len(self.open()), 1)
        self.assertEqual(out["hookSpecificOutput"], {
            "hookEventName": "PostToolUse",
            "additionalContext": "Saved as Q-1. Do not assume the answer. Go on with work that does not need it; "
                                 "it will be asked again."})

    def test_no_post_event_leaves_it_open(self):
        self.pre("Merge order?")
        self.assertEqual(len(self.open()), 1)

    def test_failure_event_leaves_it_open(self):
        self.pre("Merge order?")
        out = self.ask("PostToolUseFailure", self.asked, error="the dialog was closed")
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")
        self.assertEqual(len(self.open()), 1)

    def test_partial_answers(self):
        self.pre("A?", "B?")
        out = self.post({"answers": {"A?": "yes"}})
        self.assertEqual([i["text"] for i in self.open()], ["B?"])
        self.assertIn("Saved as Q-2.", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.answers(), {"A?": "yes"})

    def test_all_answered_says_nothing(self):
        self.pre("A?")
        self.assertIsNone(self.post({"answers": {"A?": "no"}}))
        self.assertEqual(self.open(), [])

    def chosen(self, question, label):
        self.pre(question)
        self.pre(question)  # asked again: only then are the choices offered
        self.post({"answers": {question: label}})
        item = [i for i in self.led.find([]) if i["kind"] == "question"][0]
        self.assertEqual(item["answer"], label)
        return item["status"]

    def test_work_on_it_keeps_it_as_working(self):
        self.assertEqual(self.chosen("A?", "Work on it"), "working")
        self.assertEqual(self.answers(), {})

    def test_file_it_files_it(self):
        self.assertEqual(self.chosen("A?", " file it. "), "filed")
        self.assertEqual(self.answers(), {})

    def test_drop_it_drops_it(self):
        self.assertEqual(self.chosen("A?", "Drop It"), "dropped")
        self.assertEqual(self.answers(), {})

    def test_first_answer_is_never_a_choice(self):
        self.pre("What about the legacy flag?")
        self.post({"answers": {"What about the legacy flag?": "Drop it"}})
        self.assertEqual([i["status"] for i in self.led.find([]) if i["kind"] == "question"], ["answered"])
        self.assertEqual(self.answers(), {"What about the legacy flag?": "Drop it"})

    def test_other_answers_stay_answered(self):
        labels = ("Work on the API first", "Work on items", "Do not drop it", "File it under billing",
                  "Work on it after the release", "Drop it, but keep the flag")
        for n, label in enumerate(labels):
            self.assertEqual(self.chosen("Q%d?" % n, label), "answered", label)
        self.assertEqual(len(self.answers()), len(labels))

    def test_an_own_option_of_a_question_is_never_a_choice(self):
        self.led.add("question", "The old flag?", options=("Keep it", "Drop it."))
        self.assertEqual(self.chosen("The old flag?", "Drop it"), "answered")
        self.assertEqual(self.answers(), {"The old flag?": "Drop it"})

    def test_a_recommended_own_option_is_never_a_choice(self):
        self.led.add("question", "The leftovers?", options=("File it (Recommended)", "Fix it now"))
        self.assertEqual(self.chosen("The leftovers?", "File it"), "answered")
        self.led.add("question", "The rest?", options=("File it", "Fix it now"))
        self.assertEqual(self.chosen("The rest?", "File it (Recommended)"), "answered")

    def test_only_drop_it_is_a_choice_for_a_question_saved_without_options(self):
        for n, (label, status) in enumerate((("File it", "answered"), ("Work on it", "answered"),
                                             ("Drop it", "dropped"))):
            self.led.add("question", "Saved %d?" % n)
            self.assertEqual(self.chosen("Saved %d?" % n, label), status)

    def test_a_choice_that_a_re_ask_added_is_not_an_own_option(self):
        self.led.add("question", "Postgres?", options=("yes", "no"))
        for _ in range(2):
            self.led.add("question", "Postgres?", options=("yes", "no", "Drop it"))
        self.assertEqual(self.chosen("Postgres?", "Drop it"), "dropped")

    def request(self, text="Add dark mode"):
        """An open request that is asked again with its saved wording."""
        self.led.add("request", text, now=0)
        self.pre("add  DARK mode" if text == "Add dark mode" else text)

    def test_asked_again_request_is_the_same_item(self):
        self.request()
        item, = self.led.find([])
        self.assertEqual((item["id"], item["kind"], item["text"], item["asked"], item["status"]),
                         ("R-1", "request", "Add dark mode", 2, "open"))
        self.assertGreater(item["last_asked"], 0)

    def test_choices_for_a_request(self):
        for n, (label, status) in enumerate((("Work on it (Recommended)", "working"), ("File it", "filed"),
                                             ("drop it", "dropped"))):
            text = "Request %d" % n
            self.request(text)
            self.assertIsNone(self.post({"answers": {text: label}}))
            item, = self.led.find([text])
            self.assertEqual((item["kind"], item["status"], item["answer"]), ("request", status, label))

    def test_other_answer_keeps_the_request_open_with_the_words(self):
        self.request()
        out = self.post({"answers": {self.asked[0]: "Only after the release"}})
        item, = self.led.find([])
        self.assertEqual((item["id"], item["status"], item["answer"]), ("R-1", "open", "Only after the release"))
        text = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("R-1", text)
        self.assertIn("stays open", text)
        self.assertNotIn("Do not assume", text)
        self.pre("Add dark mode")
        self.post({"answers": {"Add dark mode": "Drop it"}})
        item, = self.led.find([])
        self.assertEqual((item["status"], item["answer"]), ("dropped", "Only after the release; Drop it"))

    def test_unanswered_request_stays_one_open_item(self):
        self.request()
        out = self.post(TIMEOUT)
        self.assertIn("Saved as R-1.", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual([i["id"] for i in self.led.find([])], ["R-1"])
        self.assertEqual(len(self.open()), 1)

    def test_new_text_is_a_new_question_beside_a_request(self):
        self.request()
        self.pre("Which color?")
        self.assertEqual([i["id"] for i in self.open()], ["R-1", "Q-2"])

    def test_closed_request_is_not_reopened_by_a_question(self):
        self.led.resolve(self.led.add("request", "A?")["id"], "done")
        self.pre("A?")
        self.assertEqual([i["id"] for i in self.open()], ["Q-2"])

    def test_text_answers_with_quotes_and_commas(self):
        a, b, c = 'Use "main", or a branch?', "Ship it, today?", "Skipped?"
        for lead, tail in (("Your questions have been answered: ",
                            ". You can now continue with these answers in mind."),
                           ("The user answered: ", "")):
            with self.subTest(lead=lead):
                self.pre(a, b, c)
                self.post('%s"%s"="The "main" one, please", "%s"="Yes, ship"%s' % (lead, a, b, tail))
                self.assertEqual([i["text"] for i in self.open()], [c])
                self.assertEqual(self.answers(), {a: 'The "main" one, please', b: "Yes, ship"})

    def test_text_without_answers_leaves_all_open(self):
        self.pre("A?")
        self.post("The user did not answer the questions.")
        self.assertEqual(len(self.open()), 1)

    def test_ignored_for_subagents_and_without_a_marker_or_when_off(self):
        self.pre("A?", agent_id="a1")
        self.pre("B?", session_id="other")
        self.config(question_ledger=False)
        self.pre("C?")
        self.assertEqual(self.open(), [])

    def test_hooks_json_registers_the_hooks(self):
        with open(os.path.join(HERE, "hooks.json")) as f:
            hooks = json.load(f)["hooks"]
        for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            found = [g.get("matcher") for g in hooks[event] for h in g["hooks"]
                     if "question_ledger.py" in h["command"]]
            self.assertEqual(found, ["AskUserQuestion"], event)
        self.assertIn("due_gate.py", json.dumps(hooks["Stop"]))


class DueGate(RepoBase):
    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.state, "bin")
        os.makedirs(self.bin)
        self.env["PATH"] = self.bin + os.pathsep + self.env["PATH"]
        self.gh('echo \'{"isDraft": true, "number": 12}\'')

    def gh(self, body):
        path = os.path.join(self.bin, "gh")
        with open(path, "w") as f:
            f.write('#!/bin/sh\necho "$@" >> "%s/gh.log"\n%s\n' % (self.state, body))
        os.chmod(path, 0o755)

    def gh_calls(self):
        try:
            with open(os.path.join(self.state, "gh.log")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def old(self, kind, text, hours=5):
        return self.led.add(kind, text, now=time.time() - hours * 3600)

    def stop(self, reply="Done.", **extra):
        return self.hook("due_gate.py", hook_event_name="Stop", last_assistant_message=reply, **extra)

    def test_due_gate_blocks_once_then_waits(self):
        self.old("question", "Merge order?")
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        self.assertTrue(out["reason"].startswith(LEAD + "\n"), out["reason"])
        self.assertIn("Q-1: Merge order?", out["reason"])
        self.assertNotIn(LANDING, out["reason"])
        self.assertIsNone(self.stop())  # marked asked, due again in 4 h

    def test_a_question_offers_its_options_and_a_request_the_three_choices(self):
        self.led.add("question", "Postgres or SQLite?", options=("Postgres", "SQLite"), now=0)
        reason = self.stop()["reason"]
        self.assertIn("Q-1: Postgres or SQLite? (options: Postgres; SQLite)", reason)
        self.assertIn('offer its own options again plus "Drop it", at most 4 options, with "Drop it" only once', reason)
        self.assertIn('ledger.py resolve <Q-ID> done --answer', reason)
        self.assertNotIn("Request (R)", reason)
        self.assertNotIn("Record the choice", reason)
        self.old("request", "Add dark mode")
        reason = self.stop()["reason"]
        self.assertIn("Request (R): offer work on it, file it, or drop it.", reason)
        self.assertNotIn("Question (Q)", reason)

    def test_an_open_landing_blocks_once_in_the_reask_time(self):
        self.old("landing", "PR 7 landed")
        self.assertIn("or leave it open while a step of the user is left", self.stop()["reason"])
        self.assertEqual([self.stop() for _ in range(3)], [None] * 3)

    def test_landings_are_listed_apart(self):
        self.old("landing", "PR 7 landed")
        reason = self.stop()["reason"]
        self.assertTrue(reason.startswith(LANDING + "\n"), reason)
        self.assertNotIn("work on it", reason)
        self.old("request", "Add dark mode")
        self.old("landing", "PR 8 landed")
        reason = self.stop()["reason"]
        self.assertLess(reason.index("R-2: Add dark mode"), reason.index(LANDING))
        self.assertLess(reason.index(LANDING), reason.index("L-3: PR 8 landed"))

    def test_nothing_due_and_stop_hook_active_do_not_block_or_mark(self):
        self.old("question", "New?", hours=1)
        self.assertIsNone(self.stop())
        item = self.old("question", "Old?")
        self.assertIsNone(self.stop("Please merge #12", stop_hook_active=True))
        self.assertIsNone(self.stop(agent_id="a1"))
        self.config(due_gate=False)
        self.assertIsNone(self.stop())
        self.assertEqual(self.led.open_items()[1]["last_asked"], item["last_asked"])

    def test_reask_hours(self):
        self.old("question", "A?", hours=2)
        for value in (0, -1, "1", True, None):
            self.config(reask_hours=value)
            self.assertIsNone(self.stop(), value)
        self.config(reask_hours=1.5)
        self.assertEqual(self.stop()["decision"], "block")

    def test_due_gate_blocks_a_draft_handover(self):
        url = "https://github.com/o/r/pull/12"
        for reply, ref in (("Please merge #12", "12"), ("Ready for you to review PR #12.", "12"),
                           ("Please review %s now" % url, url)):
            with self.subTest(reply=reply):
                self.assertIn("#12 is a draft", self.stop(reply)["reason"])
                self.assertEqual(self.gh_calls()[-1], "pr view %s --json isDraft,number" % ref)

    def test_ready_claims_about_a_draft_block(self):
        url = "https://github.com/o/r/pull/12"
        for reply, ref in (("#12 is ready to merge.", "12"), ("#12 is now ready to merge", "12"),
                           ("PR #12 is ready for review", "12"), ("%s is ready for review" % url, url),
                           ("**#12** is now ready for your review", "12"), ("#12 ready for your review", "12"),
                           ("[#12](%s) is ready to merge" % url, url), ("Ready to merge: #12", "12"),
                           ("Now ready for review: %s" % url, url), ("Ready for your review: PR 12", "12")):
            with self.subTest(reply=reply):
                out = self.stop(reply)
                self.assertIsNotNone(out)
                self.assertIn("#12 is a draft", out["reason"])
                self.assertEqual(self.gh_calls()[-1], "pr view %s --json isDraft,number" % ref)

    def test_negated_ready_claims_read_nothing(self):
        for reply in ("#12 is not ready to merge", "#12 is never ready for review", "#12 is not ready for your review",
                      "#12 is not yet ready to merge", "Not ready to merge: #12", "never ready for review: #12",
                      "Not yet ready to merge: #12", "Do not yet merge #12", "Don't yet review #12",
                      "#12 will be ready to merge after CI"):
            self.assertIsNone(self.stop(reply), reply)
        self.assertEqual(self.gh_calls(), [])

    def test_no_handover_reads_nothing(self):
        for reply in ("Do not merge #12 yet", "I will never merge #12", "Please don't review #12",
                      "I merged #12", "#12 is open", "Please review the 12 files"):
            self.assertIsNone(self.stop(reply), reply)
        self.assertEqual(self.gh_calls(), [])

    def test_every_pr_of_a_long_list_is_checked(self):
        self.gh('sleep 1; if [ "$3" = 19 ]; then echo \'{"isDraft": true}\'; else echo \'{"isDraft": false}\'; fi')
        began = time.monotonic()
        reason = self.stop("\n".join("- #%d is ready to merge" % n for n in range(10, 20)))["reason"]
        self.assertLess(time.monotonic() - began, 6)  # ten calls of one second: they run at the same time
        self.assertIn("#19 is a draft", reason)
        self.assertNotIn("Not checked", reason)
        self.assertEqual(len(self.gh_calls()), 10)

    def test_prs_over_the_limit_are_named(self):
        reason = self.stop("\n".join("- #%d is ready to merge" % n for n in range(10, 22)))["reason"]
        self.assertIn("Not checked: #20, #21.", reason)
        self.assertEqual(len(self.gh_calls()), 10)

    def test_ready_pr_or_gh_failure_never_blocks(self):
        for body in ('echo \'{"isDraft": false, "number": 12}\'', "exit 1", "echo nonsense"):
            self.gh(body)
            self.assertIsNone(self.stop("Please merge #12"), body)


class SweepOpenItems(RepoBase):
    def sweep(self, *flags):
        env = dict(self.env, CLAUDE_CODE_SESSION_ID="abc")
        return subprocess.run(["bash", SWEEP_SH, "--no-fetch", "--no-projects", *flags], cwd=self.repo, env=env,
                              capture_output=True, text=True, timeout=60).stdout

    def test_open_items_come_before_stalled(self):
        self.led.add("question", "x" * 150, now=time.time() - 3 * 3600)
        out = self.sweep("--orchestrator")
        self.assertIn("\nOPEN ITEMS\n  Q-1 3h %s\n\nSTALLED\n" % ("x" * 100), out)

    def test_no_items_and_no_flag(self):
        self.assertIn("\nOPEN ITEMS\n  none\n", self.sweep("--orchestrator"))
        self.assertNotIn("OPEN ITEMS", self.sweep())


if __name__ == "__main__":
    unittest.main()
