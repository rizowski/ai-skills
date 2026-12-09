#!/usr/bin/env python3
"""PreToolUse hook on the Agent tool: deny a start that breaks the orchestrator rules.

Denies when:
  - subagent_type is "fork"
  - `model` is missing and the agent type does not pin a model in its definition
    (the plugin's agents/*.md frontmatter)
  - the agent type is in `writing_agents` (config) and `isolation` is not "worktree",
    unless the start is run_in_background and its prompt says "Read-only" or
    "Change nothing"
Config key to switch it off: "agent_guard": false. Never blocks another tool.
"""

import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READ_ONLY = re.compile(r"read-only|change nothing", re.IGNORECASE)


def pinned_agents(plugin_root=None):
    """Names (bare and plugin-prefixed) of the plugin agents that pin a model.

    `model: inherit` pins nothing. The prefix is the `name` in .claude-plugin/plugin.json,
    because the plugin folder in the cache is a version number."""
    plugin_root = plugin_root or PLUGIN_ROOT
    agents_dir = os.path.join(plugin_root, "agents")
    plugin = guard_lib.plugin_name(plugin_root)
    pinned = set()
    for path in glob.glob(os.path.join(agents_dir, "*.md")):
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        m = re.match(r"---\n(.*?)\n---", text, re.DOTALL)
        if not m:
            continue
        front = m.group(1)
        model = re.search(r"^model:\s*(\S+)", front, re.MULTILINE)
        name = re.search(r"^name:\s*(\S+)", front, re.MULTILINE)
        if model and name and model.group(1).strip("\"'").lower() != "inherit":
            pinned.update({name.group(1), plugin + ":" + name.group(1)})
    return pinned


def decide(data, cfg, pinned):
    """List of reasons to deny; empty means allow."""
    if data.get("tool_name") != "Agent":
        return []
    ti = data.get("tool_input") or {}
    kind = ti.get("subagent_type") or "general-purpose"
    reasons = []
    if kind == "fork":
        reasons.append('do not use subagent_type "fork"; start a named agent type with an explicit model')
    if not ti.get("model") and kind not in pinned:
        reasons.append(f'set `model` explicitly ("{kind}" does not pin one; workers and reviews start on sonnet)')
    if kind in guard_lib.writing_agents(cfg) and ti.get("isolation") != "worktree":
        read_only = bool(ti.get("run_in_background")) and bool(READ_ONLY.search(str(ti.get("prompt") or "")))
        if not read_only:
            reasons.append(f'"{kind}" can write code: set isolation "worktree" '
                           '(or run it in the background with a "Read-only" brief)')
    return reasons


def main():
    data = guard_lib.gate("agent_guard")
    if not data:
        return
    reasons = decide(data, guard_lib.load_config(), pinned_agents())
    if reasons:
        guard_lib.emit({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Orchestrator rules: " + "; ".join(reasons) + ".",
        }})


if __name__ == "__main__":
    guard_lib.run_safely(main)
