#!/usr/bin/env python3
"""PreToolUse guard for the issue-planning:issue-scout agent.

Reads the hook input from stdin. For the scout only, it allows one Bash command:
`gh issue list ...` or `gh issue view ...`, with no shell operator. Every other
command exits 2, which blocks it. Other agents and the main session pass untouched.
"""
import json
import re
import sys

SCOUT = "issue-planning:issue-scout"
ALLOWED = re.compile(r"^gh issue (list|view)( |$)")
# Anything that can chain, redirect or substitute another command.
OPERATORS = re.compile(r"[;&|<>`$()\\\n\r]")

try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(0)

if data.get("agent_type") != SCOUT:
    sys.exit(0)

command = ((data.get("tool_input") or {}).get("command") or "").strip()
if ALLOWED.match(command) and not OPERATORS.search(command):
    sys.exit(0)

print(
    "Blocked: the issue scout may run only `gh issue list` and `gh issue view`, "
    "with no shell operator.",
    file=sys.stderr,
)
sys.exit(2)
