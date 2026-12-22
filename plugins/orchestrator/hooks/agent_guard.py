#!/usr/bin/env python3
"""PreToolUse hook on the Agent tool: deny a start that breaks the orchestrator rules.

The prompt of a start names its role in a line `Role: <name>` in its first 5 lines, and the
settings (scripts/settings.py) name the model of each role. Denies when:
  - subagent_type is "fork"
  - the main session gives no `Role:` line. A start by a subagent (the input has `agent_id`)
    needs none, because skills such as /code-review start their own agents there
  - the role is unknown (main session only), or two `Role:` lines differ
  - `model` is missing, or is not the role's model (the Agent alias of its family: a
    setting of "claude-opus-5-6" wants "opus")
  - the role is handed off and the first 5 lines have no `Handoff failed: <reason>` line
  - `model` is the handoff name
  - the main session starts an agent type of `writing_agents` (config) and `isolation` is not
    "worktree", unless its prompt starts with "Read-only" or "Change nothing" (after any
    `Role:`, `Handoff failed:` and blank lines). A helper of a subagent, such as one that
    /simplify starts in a worker, must see the tree of its parent, so it needs none
In a subagent's start, a `Role:` line counts only when its whole value is a known role; any
other such line is prose and is ignored. The main session is strict. All problems of one start
are in one deny text, each with its fix. The input is never rewritten, because auto mode can
refuse a rewritten call. A broken settings file denies a main-session start with the file
and the problem; a subagent's start is then checked only for fork.
Config key to switch it off: "agent_guard": false. Never blocks another tool.
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402  (also puts scripts/ on sys.path)
import settings  # noqa: E402

READ_ONLY = re.compile(r"\W*(?:read-only|change nothing)\b", re.IGNORECASE)  # at the start only
ROLE_LINE = re.compile(r"\s*role\s*:\s*(.*?)\s*$", re.IGNORECASE)
FAILED_LINE = re.compile(r"\s*handoff failed\s*:\s*(.*?)\s*$", re.IGNORECASE)
HEADER_LINES = 5


def header(prompt):
    """(role names, has a handoff failure with a reason) from the first lines of a prompt."""
    lines = prompt.splitlines()[:HEADER_LINES]
    roles = [m.group(1) for m in map(ROLE_LINE.match, lines) if m]
    return roles, any(m and m.group(1) for m in map(FAILED_LINE.match, lines))


def body(prompt):
    """The prompt without its leading blank, `Role:` and `Handoff failed:` lines."""
    lines = prompt.splitlines()
    while lines and (not lines[0].strip() or ROLE_LINE.match(lines[0]) or FAILED_LINE.match(lines[0])):
        del lines[0]
    return "\n".join(lines)


def role_name(written, merged):
    """The configured role that `written` names, without regard to case, else None."""
    return next((r for r in merged["models"] if r.lower() == written.lower()), None)


def role_list(merged):
    """One line that names every role with the model to start it on."""
    parts = []
    for role in merged["models"]:
        skill, model = settings.resolve(role, merged)
        parts.append("%s %s%s" % (role, settings.agent_alias(model),
                                  " (handoff first: %s)" % skill if skill else ""))
    return ", ".join(parts)


def handoff_name_reason(model, role, merged):
    """The problem with a `model` that is the handoff name, or [] for any other model. The
    handoff skill is offered only when `role` is handed off. `role` is None when the start
    names no known role; the fix is then the `fallback` model."""
    name = merged["handoff"]["name"][0]
    if not name or model != name:
        return []
    skill, value = settings.resolve(role or "fallback", merged)
    offer = f'load the skill "{skill}" and follow it, or ' if role and skill else ""
    return [f'"{name}" is a handoff worker, not an Agent model: {offer}set `model` to "{settings.agent_alias(value)}"']


def role_reasons(ti, merged, subagent):
    """Problems with the role, the model and the handoff of one start."""
    model = ti.get("model")
    written, failed = header(str(ti.get("prompt") or ""))
    if subagent:  # skills write prose such as "Role: You are a reviewer" there
        written = [w for w in written if role_name(w, merged)]
    named = {role_name(w, merged) or w for w in written}
    role = role_name(written[0], merged) if len(named) == 1 else None
    reasons = handoff_name_reason(model, role, merged)
    if len(named) > 1:
        reasons.append(f"the prompt has {len(named)} different `Role:` lines: keep one")
        return reasons
    if not written:
        if not subagent:
            reasons.append('add a line "Role: <name>" in the first 5 lines of the prompt and set `model` to '
                           f"that role's model (roles: {role_list(merged)})")
        return reasons
    if not role:
        reasons.append(f'unknown role "{written[0]}": write "Role: <name>" with one of these roles and '
                       f"its model: {role_list(merged)}")
        return reasons
    hskill, value = settings.resolve(role, merged)
    want = settings.agent_alias(value)
    if not model:
        reasons.append(f'role "{role}" uses model "{want}": set `model` to "{want}"')
    elif model not in (want, value, merged["handoff"]["name"][0]):
        reasons.append(f'role "{role}" uses model "{want}", not "{model}": set `model` to "{want}"')
    if hskill and not failed:
        reasons.append(f'role "{role}" is handed off: load the skill "{hskill}" and follow it; only if the '
                       f'handoff fails, add a line "Handoff failed: <reason>" in the first 5 lines and use model "{want}"')
    return reasons


def decide(data, cfg, merged=None, broken=None):
    """List of reasons to deny; empty means allow. `merged` is settings.load(); it is None
    when the settings file is broken, and `broken` is then the SettingsError text."""
    if data.get("tool_name") != "Agent":
        return []
    ti = data.get("tool_input") or {}
    kind = ti.get("subagent_type") or "general-purpose"
    subagent = bool(data.get("agent_id"))
    reasons = []
    if kind == "fork":
        reasons.append('do not use subagent_type "fork": start a named agent type with an explicit model')
    if merged:
        reasons += role_reasons(ti, merged, subagent)
    elif not subagent:
        reasons.append(f"the model settings are broken, so no role has a model: fix that file ({broken})")
    if not subagent and kind in guard_lib.writing_agents(cfg) and ti.get("isolation") != "worktree":
        if not READ_ONLY.match(body(str(ti.get("prompt") or ""))):
            reasons.append(f'"{kind}" can write code: set isolation "worktree" '
                           '(or give it a "Read-only" brief)')
    return reasons


def main():
    data = guard_lib.gate("agent_guard")
    if not data or data.get("tool_name") != "Agent":
        return
    merged, broken = None, None
    try:
        merged = settings.load(data.get("cwd"))
    except settings.SettingsError as e:
        broken = str(e)
    reasons = decide(data, guard_lib.load_config(), merged, broken)
    if reasons:
        guard_lib.emit({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Orchestrator rules: " + "; ".join(reasons) + ".",
        }})


if __name__ == "__main__":
    guard_lib.run_safely(main)
