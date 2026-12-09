"""SubagentStop hook: send a weak worker report back to the subagent, once.

SubagentStop fires when any subagent ends, background ones included (their report
reaches the orchestrator later as a task notice, where a PostToolUse hook never sees it).
It blocks (decision "block", which keeps the subagent running with the reason as its next
instruction) when the subagent changed code and its final message
  - has no line that names a check with an exit code, or
  - claims in the first person and past tense that a /code-review ran ("I ran /code-review",
    "ran /code-review", "code review: done"). Only the orchestrator runs it. A plan such as
    "the orchestrator will run /code-review" or "please run /code-review" passes.
"Changed code" is decided from facts, not from text patterns:
  - the `agent_type` must be able to write: never the plugin's scout, Explore, Plan,
    claude-code-guide or statusline-setup, and, when it is known, it must be in the
    `writing_agents` config list
  - and the agent's own transcript must show an Edit, Write or NotebookEdit call or a
    `git commit` command (or the agent's cwd is a worktree under .claude/worktrees with
    commits that no remote has)
Never when stop_hook_active is true. Config key to switch it off: "report_check": false.

Input fields used (SubagentStop): session_id, agent_type, agent_transcript_path,
last_assistant_message, stop_hook_active, cwd. The parent's transcript_path is never read
(its file name only matches the session marker).
"""

import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402

READ_ONLY_TYPES = {"explore", "plan", "claude-code-guide", "statusline-setup", "scout"}
WRITE_TOOLS = {"Edit", "Write", "NotebookEdit"}
GIT_COMMIT = re.compile(r"\bgit\b[^\n;&|]*\bcommit\b")
CHECK_LINE = re.compile(r"(test|check|lint|type|build|unittest|pytest|format|fmt)[^\n]*"
                        r"\b(exit(?:ed)?(?: code| status)?\s*[=:]?\s*\d+|rc\s*=\s*\d+)", re.IGNORECASE)
REVIEW_NAME = r"/?code[- ]review"
REVIEW_CLAIMS = [
    re.compile(r"\b(?:I|we)\s+(?:ran|completed|finished|performed|(?:have|had|already|just)\s+(?:already\s+)?run)\b[^\n]*"
               + REVIEW_NAME, re.IGNORECASE),
    re.compile(r"^\W*(?:ran|completed|finished)\s+(?:the\s+)?" + REVIEW_NAME, re.IGNORECASE),
    re.compile(REVIEW_NAME + r"\s*(?:[:=-]|\bis\b|\bwas\b)\s*(?:done|passed|complete[d]?|clean)\b", re.IGNORECASE),
]
NEGATION = re.compile(r"\b(not|never|no|n't|without|skipped|did not|do not)\b", re.IGNORECASE)
WORKTREE = ".claude/worktrees"


def read_records(path):
    """Parsed JSONL records of a transcript. An unreadable file gives []."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def message_parts(rec):
    msg = rec.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "assistant":
        return None
    content = msg.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [p for p in content or [] if isinstance(p, dict)]


def last_assistant_text(records):
    """Text of the last assistant message that has any, plus a handback call's message."""
    for rec in reversed(records):
        parts = message_parts(rec)
        if parts is None:
            continue
        texts = []
        for p in parts:
            if p.get("type") == "text":
                texts.append(str(p.get("text", "")))
            elif p.get("type") == "tool_use" and p.get("name") == "SubagentHandback":
                texts.append(str((p.get("input") or {}).get("message", "")))
        if any(texts):
            return "\n".join(texts)
    return ""


def wrote_code(records):
    """True when the agent's own transcript shows a file edit or a git commit."""
    for rec in records:
        for p in message_parts(rec) or []:
            if p.get("type") != "tool_use":
                continue
            if p.get("name") in WRITE_TOOLS:
                return True
            if p.get("name") == "Bash" and GIT_COMMIT.search(str((p.get("input") or {}).get("command", ""))):
                return True
    return False


def can_write(agent_type, cfg):
    """False for a read-only type, or for a known type that is not a writing agent."""
    if not agent_type:
        return True  # unknown: the transcript evidence decides
    bare = agent_type.split(":")[-1].lower()
    if bare in READ_ONLY_TYPES or agent_type.lower() in READ_ONLY_TYPES:
        return False
    return agent_type in guard_lib.writing_agents(cfg)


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


def problems(text, changed):
    if not text.strip() or len(text) < 40:
        return []
    out = []
    if changed and not CHECK_LINE.search(text):
        out.append("add the checks you ran, one line each, with the command and its exit code")
    for ln in text.splitlines():
        if any(r.search(ln) for r in REVIEW_CLAIMS) and not NEGATION.search(ln):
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
    cfg = guard_lib.load_config()
    records = read_records(data["agent_transcript_path"]) if data.get("agent_transcript_path") else []
    text = last_assistant_text(records) or str(data.get("last_assistant_message") or "")
    if not text.strip():
        return
    changed = can_write(data.get("agent_type"), cfg) and (wrote_code(records) or worktree_has_commits(data.get("cwd")))
    notes = problems(text, changed)
    if notes:
        guard_lib.emit({"decision": "block", "reason": "Your report is not ready: " + "; ".join(notes)
                        + ". Then send your final message again."})


if __name__ == "__main__":
    guard_lib.run_safely(main)
