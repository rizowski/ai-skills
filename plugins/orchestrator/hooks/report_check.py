#!/usr/bin/env python3
"""SubagentStop hook: send a weak worker report back to the subagent, once.

SubagentStop fires when any subagent ends, background ones included (their report
reaches the orchestrator later as a task notice, where a PostToolUse hook never sees it).
It blocks (decision "block", which keeps the subagent running with the reason as its next
instruction) when the subagent changed code and its final message
  - has no line that names a check with an exit code, or
  - claims that a /code-review ran (only the orchestrator runs it).
"Changed code" means the final message names a commit or a worktree path, or the subagent
ran in a worktree (cwd under .claude/worktrees) that holds commits no remote has.
Never when stop_hook_active is true. Config key to switch it off: "report_check": false.

Input fields used (SubagentStop): session_id, transcript_path (the parent session's),
agent_transcript_path, last_assistant_message, stop_hook_active, cwd.
"""

import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402

COMMIT = re.compile(r"\bcommit(?:ted|s)?\b[^\n]*\b[0-9a-f]{7,40}\b|\b[0-9a-f]{7,40}\b[^\n]*\bcommit", re.IGNORECASE)
CHECK_LINE = re.compile(r"(test|check|lint|type|build|unittest|pytest|format|fmt)[^\n]*"
                        r"\b(exit(?:ed)?(?: code| status)?\s*[=:]?\s*\d+|rc\s*=\s*\d+)", re.IGNORECASE)
REVIEW_LINE = re.compile(r"/code-review|code-review", re.IGNORECASE)
NEGATION = re.compile(r"\b(not|never|no|n't|without|skipped|did not|do not)\b", re.IGNORECASE)
WORKTREE = ".claude/worktrees"


def last_assistant_text(path):
    """Text of the last assistant message in a JSONL transcript, plus any handback message."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    for raw in reversed(lines):
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) else None
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        parts = []
        for p in content or []:
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(str(p.get("text", "")))
            elif isinstance(p, dict) and p.get("type") == "tool_use" and p.get("name") == "SubagentHandback":
                parts.append(str((p.get("input") or {}).get("message", "")))
        if any(parts):
            return "\n".join(parts)
    return ""


def final_message(data):
    """The subagent's last words. A handback call carries the report, so read the transcript too."""
    texts = [str(data.get("last_assistant_message") or "")]
    for key in ("agent_transcript_path", "transcript_path"):
        if data.get(key):
            texts.append(last_assistant_text(data[key]))
            break
    return "\n".join(t for t in texts if t)


def worktree_has_commits(cwd):
    """True when cwd is a worktree under .claude/worktrees with commits that no remote has."""
    if not cwd or WORKTREE not in cwd:
        return False
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-list", "--count", "HEAD", "--not", "--remotes"],
                             capture_output=True, text=True, timeout=4)
        return out.returncode == 0 and int(out.stdout.strip() or 0) > 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def problems(text, changed_in_tree):
    if not text.strip() or len(text) < 40:
        return []
    changed = changed_in_tree or WORKTREE in text or bool(COMMIT.search(text))
    out = []
    if changed and not CHECK_LINE.search(text):
        out.append("add the checks you ran, one line each, with the command and its exit code")
    for ln in text.splitlines():
        if REVIEW_LINE.search(ln) and re.search(r"\b(ran|run|done|completed|passed|reviewed|clean)\b", ln, re.I) \
                and not NEGATION.search(ln):
            out.append("drop the claim that a /code-review ran (only the orchestrator runs it)")
            break
    return out


def session_ok(data):
    """The marker is keyed by the parent session id; accept the id in transcript_path too."""
    if guard_lib.has_marker(data.get("session_id")):
        return True
    base = os.path.basename(str(data.get("transcript_path") or ""))
    return guard_lib.has_marker(os.path.splitext(base)[0])


def main():
    data = guard_lib.gate("report_check", require_marker=False)
    if not data or data.get("stop_hook_active") or not session_ok(data):
        return
    notes = problems(final_message(data), worktree_has_commits(data.get("cwd")))
    if notes:
        guard_lib.emit({"decision": "block", "reason": "Your report is not ready: " + "; ".join(notes)
                        + ". Then send your final message again."})


if __name__ == "__main__":
    guard_lib.run_safely(main)
