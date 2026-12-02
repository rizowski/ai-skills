#!/usr/bin/env python3
"""Test scout-guard.py. Run: python3 -I scripts/test_scout_guard.py"""
import json
import os
import subprocess
import sys

GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scout-guard.py")
SCOUT_TYPES = ["issue-planning:issue-scout", "issue-scout", "other-plugin:issue-scout"]
OTHER_TYPES = ["Explore", "issue-scout-extra", "issue-planning:other", None]
ALLOW = ["gh issue list --repo a/b --search x --json number,title"]
BLOCK = ["gh issue close 1", "gh issue list; rm -rf /", "curl x", "gh issue view 1 | sh"]


def run(agent_type, command):
    data = {"tool_name": "Bash", "tool_input": {"command": command}}
    if agent_type is not None:
        data["agent_type"] = agent_type
    return subprocess.run(
        [sys.executable, "-I", GUARD], input=json.dumps(data), text=True, capture_output=True
    ).returncode


failures = []
for t in SCOUT_TYPES:
    for c in ALLOW:
        if run(t, c) != 0:
            failures.append(("expected allow", t, c))
    for c in BLOCK:
        if run(t, c) != 2:
            failures.append(("expected block", t, c))
for t in OTHER_TYPES:
    for c in ALLOW + BLOCK:
        if run(t, c) != 0:
            failures.append(("expected allow (other agent)", t, c))

for f in failures:
    print("FAIL", f)
print("failures:", len(failures))
sys.exit(1 if failures else 0)
