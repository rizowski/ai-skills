#!/usr/bin/env python3
"""PreToolUse, PostToolUse and PostToolUseFailure hook on AskUserQuestion: keep every question.

Pre saves each question as open in the ledger (scripts/ledger.py). A question with the text of
an open request is that request, asked again. Post resolves the questions that have an answer.
On a re-ask only (the same text was asked before), "work on it", "file it" or "drop it" sets
working, filed or dropped. For a request, the answer only has to start with it. For a question it
has to be the whole answer, and not one of the question's first options ("(Recommended)" does not
count). For a question that was saved without options, only "drop it" does this. Every other answer
sets a question to answered. A request stays open with that answer saved, because only those three
choices settle it, and the session is told so. A dialog that times out, is closed or gets no Post
event leaves its questions open. Subagents do not ask the user, so their calls are ignored. Config
key to switch it off: "question_ledger": false.
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402  (also puts scripts/ on sys.path)
from ledger import Ledger  # noqa: E402

NO_ANSWER = "No response after"
# The choices that due_gate asks to offer for a waiting item, and the status each one sets.
CHOICES = {"work on it": "working", "file it": "filed", "drop it": "dropped"}
CHOICE = re.compile(r"\s*(%s)\b" % "|".join(CHOICES), re.IGNORECASE)
BARE_CHOICE = re.compile(r"\s*(%s)\s*\.?\s*(?:\(recommended\)\s*)?" % "|".join(CHOICES), re.IGNORECASE)


def answers_of(tool_response, questions):
    """{question: answer} for the questions of the call that the user answered.

    tool_response is an object with `answers`, or text with "question"="answer" pairs. Questions
    and answers can hold quotes and commas, so the pairs are found by the known question texts."""
    if isinstance(tool_response, dict):
        found = tool_response.get("answers")
        if not isinstance(found, dict):
            return {}
        return {q: str(found[q]) for q in questions if found.get(q)}
    text = str(tool_response or "")
    if text.startswith(NO_ANSWER):
        return {}
    marks = sorted((m.start(), m.end(), q) for q in questions
                   for m in [re.search(re.escape('"%s"="' % q), text)] if m)
    answers = {}
    for n, (_, start, question) in enumerate(marks):
        if n + 1 < len(marks):
            answer = text[start:marks[n + 1][0]].rstrip(", ")[:-1]
        else:
            answer = text[start:text.rfind('"')]
        if answer:
            answers[question] = answer
    return answers


def choice_of(item, answer):
    """The choice ("drop it") that this answer to a re-asked item makes, or None."""
    if item["asked"] < 2:
        return None
    if item["kind"] == "request":
        found = CHOICE.match(answer)
        return found and found.group(1).lower()
    options = item.get("first_options") or ("work on it", "file it")  # saved without options: they are its own
    found, *own = [m and m.group(1).lower() for m in map(BARE_CHOICE.fullmatch, [answer, *options])]
    return None if found in own else found


def main():
    data = guard_lib.gate("question_ledger")
    if not data or data.get("agent_id") or data.get("tool_name") != "AskUserQuestion":
        return
    asked = (data.get("tool_input") or {}).get("questions") or []
    questions = [q["question"] for q in asked]
    led = Ledger(data.get("cwd") or os.getcwd())
    event = data.get("hook_event_name")
    if event == "PreToolUse":
        for q in asked:
            led.add("question", q["question"], options=[o["label"] for o in q.get("options") or []])
        return
    answers = answers_of(data.get("tool_response"), questions)
    missed, unsettled = [], []
    for question in questions:
        item = led.open_item("question", question)
        if item is None:
            continue
        if question in answers:
            choice = choice_of(item, answers[question])
            status, answer = CHOICES[choice] if choice else "answered", answers[question]
            if item["kind"] == "request":
                answer = "; ".join(filter(None, (item["answer"], answer)))  # keep the words of an earlier ask
                if not choice:
                    status = "open"
                    unsettled.append(item["id"])
            led.resolve(item["id"], status, answer=answer)
        else:
            missed.append(item["id"])
    notes = []
    if missed:
        notes.append("Saved as %s. Do not assume the answer. Go on with work that does not need it; "
                     "it will be asked again." % ", ".join(missed))
    if unsettled:
        notes.append("The answer is saved on %s, which stays open because it is none of: work on it, file it, "
                     "drop it. Do what the answer says. When it settles the request, run ledger.py resolve with "
                     "done, working, filed or dropped." % ", ".join(unsettled))
    if notes:
        guard_lib.emit({"hookSpecificOutput": {"hookEventName": event, "additionalContext": " ".join(notes)}})


if __name__ == "__main__":
    guard_lib.run_safely(main)
