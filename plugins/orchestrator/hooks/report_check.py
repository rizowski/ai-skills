#!/usr/bin/env python3
"""PostToolUse hook on the Agent tool: remind the orchestrator about a weak worker report.

It adds context (never a block) when the finished agent changed code (a worktree
isolation, a worktree path, or a named commit) and
  - the report has no line that names a check with an exit code, or
  - the report claims a /code-review ran (only the orchestrator runs it).
A background start returns at once without a report, so it is skipped; the report
arrives later as a task notice and is not seen by this hook.
Config key to switch it off: "report_check": false.
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402

COMMIT = re.compile(r"\bcommit(?:ted|s)?\b[^\n]*\b[0-9a-f]{7,40}\b|\b[0-9a-f]{7,40}\b[^\n]*\bcommit", re.IGNORECASE)
CHECK_LINE = re.compile(r"(test|check|lint|type|build|unittest|pytest|format|fmt)[^\n]*"
                        r"\b(exit(?:ed)?(?: code| status)?\s*[=:]?\s*\d+|rc\s*=\s*\d+)", re.IGNORECASE)
REVIEW_LINE = re.compile(r"/code-review|code-review", re.IGNORECASE)
NEGATION = re.compile(r"\b(not|never|no|n't|without|skipped|did not|do not)\b", re.IGNORECASE)


def report_text(resp):
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        if isinstance(resp.get("content"), list):
            return "\n".join(str(p.get("text", "")) for p in resp["content"] if isinstance(p, dict))
        return str(resp.get("content") or resp.get("result") or resp.get("text") or "")
    if isinstance(resp, list):
        return "\n".join(report_text(r) for r in resp)
    return ""


def reminders(tool_input, text):
    if not text.strip() or len(text) < 40:
        return []
    changed = (tool_input or {}).get("isolation") == "worktree" or ".claude/worktrees" in text or bool(COMMIT.search(text))
    out = []
    if changed and not CHECK_LINE.search(text):
        out.append("The report changed code but names no checks with exit codes. Ask the worker for each "
                   "check it ran and its exit code (a message to it, not a new run of yours).")
    for ln in text.splitlines():
        if REVIEW_LINE.search(ln) and re.search(r"\b(ran|run|done|completed|passed|reviewed|clean)\b", ln, re.I) \
                and not NEGATION.search(ln):
            out.append("The report claims a /code-review ran. Only the orchestrator runs it; treat that "
                       "claim as unverified and run the review yourself.")
            break
    return out


def main():
    data = guard_lib.gate("report_check")
    if not data or data.get("tool_name") != "Agent":
        return
    notes = reminders(data.get("tool_input"), report_text(data.get("tool_response")))
    if notes:
        guard_lib.emit({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                               "additionalContext": "Orchestrator reminder: " + " ".join(notes)}})


if __name__ == "__main__":
    guard_lib.run_safely(main)
