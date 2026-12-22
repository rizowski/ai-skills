#!/usr/bin/env python3
"""PreToolUse, PostToolUse and PostToolUseFailure hook on AskUserQuestion: keep every question.

Pre saves each question as open in the ledger (scripts/ledger.py). Post resolves the
questions that have an answer. On a re-ask only (the same text was asked before), an answer
that starts with "work on it", "file it" or "drop it" sets working, filed or dropped; every
other answer sets answered. A dialog that times out, is closed or gets no Post event leaves
its questions open. Subagents do not ask the user, so their calls are ignored. Config key to switch it off: "question_ledger": false.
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
    missed = []
    for question in questions:
        item = led.open_item("question", question)
        if item is None:
            continue
        if question in answers:
            choice = item["asked"] > 1 and CHOICE.match(answers[question])
            status = CHOICES[choice.group(1).lower()] if choice else "answered"
            led.resolve(item["id"], status, answer=answers[question])
        else:
            missed.append(item["id"])
    if missed:
        guard_lib.emit({"hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": "Saved as %s. Do not assume the answer. Go on with work that does not need it; "
                                 "it will be asked again." % ", ".join(missed),
        }})


if __name__ == "__main__":
    guard_lib.run_safely(main)
