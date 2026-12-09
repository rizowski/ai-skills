#!/usr/bin/env python3
"""Stop hook: block once with a compact list when the user's open PRs or worktrees need action.

Runs `pr_watch.py --snapshot` and `worktree_sweep.py --quiet --no-fetch` (in parallel,
6 to 12 s timeouts). It blocks only when an open PR has a failed check or a merge
conflict, or a worktree is removable. Rules:
  - never when stop_hook_active is true
  - at most once per 10 minutes per session
  - never twice with the same content (a hash is kept in the state folder)
  - any error or timeout: exit 0 without output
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


def run_script(name, args):
    try:
        out = subprocess.run([sys.executable, "-I", os.path.join(SCRIPTS, name)] + args,
                             capture_output=True, text=True, timeout=TIMEOUT)
        return out.stdout if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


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
        lines.append(f"{m.group(1)} removable worktree(s): run worktree_sweep.py --apply")
    return lines


def should_run(state, sid, now):
    return now - state.get(sid, {}).get("ts", 0) >= MIN_GAP


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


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
        wt = pool.submit(run_script, "worktree_sweep.py", ["--quiet", "--no-fetch"])
        lines = problems(pr.result(), wt.result())
    digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    entry = state.get(sid, {})
    block = bool(lines) and entry.get("hash") != digest
    state[sid] = {"ts": now, "hash": digest if lines else entry.get("hash", "")}
    os.makedirs(guard_lib.state_dir(), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f)
    if block:
        guard_lib.emit({"decision": "block", "reason": "Needs action before you stop:\n" + "\n".join(lines)})


if __name__ == "__main__":
    guard_lib.run_safely(main)
