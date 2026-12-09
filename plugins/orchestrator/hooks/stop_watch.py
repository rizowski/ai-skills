#!/usr/bin/env python3
"""Stop hook: block once with a compact list when the user's open PRs or worktrees need action.

Runs `pr_watch.py --snapshot` and `worktree_sweep.py --quiet --no-fetch` (in parallel,
12 s timeout). It blocks only when an open PR has a failed check or a merge conflict, or
a worktree is removable. Rules:
  - never when stop_hook_active is true
  - at most once per 10 minutes per session
  - never twice with the same content (a hash is kept in the state folder; the state file
    is written atomically and sessions older than 7 days are dropped)
  - an empty list clears the stored hash, so a problem that returns alerts again
  - a script that fails or times out adds nothing; the hash of the partial content is stored,
    so the same partial alert never repeats, and a fuller list later alerts
  - any error: exit 0 without output
Config key to switch it off: "stop_watch": false.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
MIN_GAP = 600
TIMEOUT = 12
SWEEP_BUDGET = 9
STATE_MAX_AGE = 7 * 24 * 3600


def run_script(name, args):
    """The script's stdout, or None when it failed or ran out of time."""
    try:
        out = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, name)] + args,
                             capture_output=True, text=True, timeout=TIMEOUT)
        return out.stdout if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def problems(pr_text, wt_text):
    """Compact lines for what needs action; empty list means all quiet."""
    lines = []
    for ln in pr_text.splitlines():
        m = re.match(r"#(\d+) OPEN\b.*?merge=(\S+) checks=(\S+)", ln)
        if not m:
            continue
        num, merge, checks = m.groups()
        bits = []
        if checks in ("FAILURE", "ERROR"):
            bits.append("failed check")
        if merge == "CONFLICTING":
            bits.append("conflict")
        if bits:
            lines.append(f"PR #{num}: {', '.join(bits)}")
    m = re.search(r"(\d+) removable", wt_text)
    if m and int(m.group(1)) > 0:
        lines.append(f"{m.group(1)} removable worktree(s): run python3 -I {os.path.join(SCRIPTS, 'worktree_sweep.py')} --apply")
    return lines


def should_run(state, sid, now):
    return now - state.get(sid, {}).get("ts", 0) >= MIN_GAP


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def prune_state(state, now):
    """Drop sessions whose last notice is older than seven days."""
    return {k: v for k, v in state.items()
            if isinstance(v, dict) and now - v.get("ts", 0) <= STATE_MAX_AGE}


def main():
    data = guard_lib.gate("stop_watch")
    if not data or data.get("stop_hook_active"):
        return
    sid = guard_lib.safe_id(data["session_id"])
    path = os.path.join(guard_lib.state_dir(), "stop_watch.json")
    state = load_state(path)
    now = time.time()
    if not should_run(state, sid, now):
        return
    with ThreadPoolExecutor(2) as pool:
        pr = pool.submit(run_script, "pr_watch.py", ["--snapshot"])
        wt = pool.submit(run_script, "worktree_sweep.py", ["--quiet", "--no-fetch", "--budget", str(SWEEP_BUDGET)])
        pr_text, wt_text = pr.result(), wt.result()
    lines = problems(pr_text or "", wt_text or "")
    digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    entry = state.get(sid, {})
    failed = pr_text is None or wt_text is None
    block = bool(lines) and digest not in (entry.get("hash"), entry.get("partial"))
    # A full run stores its hash; an empty list clears it, so a problem that returns alerts
    # again. A run where a script failed or timed out never changes the stored hash, so it
    # cannot clear or replace a full alert; it keeps its own hash in "partial", so the same
    # partial alert never repeats, and a fuller list later has another hash and alerts.
    if failed:
        state[sid] = {"ts": now, "hash": entry.get("hash", ""), "partial": digest if lines else ""}
    else:
        state[sid] = {"ts": now, "hash": digest if lines else ""}
    guard_lib.write_json_atomic(path, prune_state(state, now))
    if block:
        guard_lib.emit({"decision": "block", "reason": "Needs action before you stop:\n" + "\n".join(lines)})


if __name__ == "__main__":
    guard_lib.run_safely(main)
