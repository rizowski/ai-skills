#!/usr/bin/env python3
"""PreToolUse hook on the Agent tool: deny a start that breaks the orchestrator rules.

Denies when:
  - subagent_type is "fork"
  - `model` is missing and the agent type is a built-in type (general-purpose, Explore, Plan)
    or a defined type that pins no model (none, or `model: inherit`). A type whose
    definition sets a model counts as pinned: this plugin's agents, the project's
    .claude/agents/*.md (the session cwd), ~/.claude/agents/*.md and the newest installed
    version of every other plugin. An unknown type is allowed.
  - the agent type is in `writing_agents` (config) and `isolation` is not "worktree",
    unless its prompt starts with "Read-only" or "Change nothing"
A bare agent name resolves like Claude Code does: a project agent wins over a user agent,
and both win over a plugin agent of the same name (`<plugin>:<name>` names that plugin's).
An agent file that cannot be read or decoded is skipped; the others still count.
The deny text for a missing model lists the model of each role from scripts/settings.py. A broken
settings file denies the start with the file and the problem.
Config key to switch it off: "agent_guard": false. Never blocks another tool.
"""

import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402  (also puts scripts/ on sys.path)
import settings  # noqa: E402

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READ_ONLY = re.compile(r"\W*(?:read-only|change nothing)\b", re.IGNORECASE)  # at the start only


BUILTIN_TYPES = {"general-purpose", "explore", "plan"}


def read_definition(path):
    """(name, model) from an agent file's frontmatter; model is None when it sets none."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return None
    m = re.match(r"---\r?\n(.*?)\r?\n---", text, re.DOTALL)
    if not m:
        return None
    model = re.search(r"^model:[ \t]*(\S+)", m.group(1), re.MULTILINE)
    name = re.search(r"^name:[ \t]*(\S+)", m.group(1), re.MULTILINE)
    stem = os.path.splitext(os.path.basename(path))[0]
    return (name.group(1).strip("\"'") if name else stem), (model.group(1).strip("\"'") if model else None)


def version_key(folder):
    parts = re.split(r"[.\-+]", os.path.basename(folder))
    return [(0, int(p)) if p.isdigit() else (-1, 0) for p in parts] + [(-2, os.path.basename(folder))]


def agent_dirs(plugin_root, cwd, home):
    """(folder, plugin name or None) of every place an agent definition can live, in
    Claude Code's priority order: project, user, then plugins (this one first)."""
    dirs = []
    if cwd:
        dirs.append((os.path.join(cwd, ".claude", "agents"), None))
    dirs.append((os.path.join(home, ".claude", "agents"), None))
    dirs.append((os.path.join(plugin_root, "agents"), guard_lib.plugin_name(plugin_root)))
    cache = os.path.join(home, ".claude", "plugins", "cache")
    own = os.path.realpath(plugin_root)
    for plugin_dir in glob.glob(os.path.join(cache, "*", "*")):
        versions = [v for v in glob.glob(os.path.join(plugin_dir, "*")) if os.path.isdir(v)]
        if versions:
            root = max(versions, key=version_key)
            if os.path.realpath(root) != own:
                dirs.append((os.path.join(root, "agents"), guard_lib.plugin_name(root)))
    return dirs


def agent_models(plugin_root=None, cwd=None, home=None):
    """{agent type: model or None} for every definition found. A plugin agent is listed
    under `<plugin>:<name>`, and under its bare name only when no place earlier in the
    priority order (project, user, an earlier plugin) defines that name. The prefix is the
    `name` in .claude-plugin/plugin.json, because the plugin folder in the cache is a
    version number. `model: inherit` pins nothing (None)."""
    models = {}
    for folder, plugin in agent_dirs(plugin_root or PLUGIN_ROOT, cwd, home or os.path.expanduser("~")):
        for path in sorted(glob.glob(os.path.join(folder, "*.md"))):
            found = read_definition(path)
            if not found:
                continue
            name, model = found
            pinned = model if model and model.lower() != "inherit" else None
            for key in ([name, plugin + ":" + name] if plugin else [name]):
                models.setdefault(key, pinned)  # the first place in priority order decides
    return models


def pinned_agents(plugin_root=None, cwd=None, home=None):
    """Agent types whose definition sets a model (`model: inherit` pins nothing)."""
    return {k for k, v in agent_models(plugin_root, cwd, home).items() if v}


def models_hint(merged):
    """One line that names the model of each role, from the merged settings."""
    return ", ".join("%s %s" % (role, merged["models"][role][0]) for role in settings.ROLES)


def decide(data, cfg, models, hint="", broken=None, handoff=None):
    """List of reasons to deny; empty means allow. `models` is the agent_models() dict.
    `hint` is models_hint(): it tells the orchestrator which model each role uses.
    `handoff` is (name, skill, fallback model) when settings name a handoff worker.
    `broken` is the SettingsError text when the settings file is broken: only a start that
    needs the settings (no explicit model) is denied for it.

    An explicit model is required for a built-in type and for a defined type that pins
    none. A type with no known definition is allowed."""
    if data.get("tool_name") != "Agent":
        return []
    ti = data.get("tool_input") or {}
    kind = ti.get("subagent_type") or "general-purpose"
    reasons = []
    if kind == "fork":
        reasons.append('do not use subagent_type "fork"; start a named agent type with an explicit model')
    if not ti.get("model") and not models.get(kind) and (kind.lower() in BUILTIN_TYPES or kind in models):
        if broken:
            reasons.append(f'"{kind}" pins no model, and the model settings are broken ({broken})')
        else:
            reasons.append(f'"{kind}" pins no model, so set `model` explicitly' + (f' (settings: {hint})' if hint else ''))
    if handoff and ti.get("model") == handoff[0]:
        reasons.append(f'"{handoff[0]}" is a handoff worker, not an Agent model: load the skill "{handoff[1]}" and '
                       f'follow it, or start the agent on the fallback model "{handoff[2]}"')
    if kind in guard_lib.writing_agents(cfg) and ti.get("isolation") != "worktree":
        if not READ_ONLY.match(str(ti.get("prompt") or "")):
            reasons.append(f'"{kind}" can write code: set isolation "worktree" '
                           '(or give it a "Read-only" brief)')
    return reasons


def main():
    data = guard_lib.gate("agent_guard")
    if not data:
        return
    hint, broken, handoff = "", None, None
    try:
        merged = settings.load(data.get("cwd"))
        hint = models_hint(merged)
        name = merged["handoff"]["name"][0]
        if name:
            handoff = (name, merged["handoff"]["skill"][0], merged["models"]["escalation"][0])
    except settings.SettingsError as e:  # loud, but only for starts that need the settings
        broken = str(e)
    reasons = decide(data, guard_lib.load_config(), agent_models(cwd=data.get("cwd")), hint, broken, handoff)
    if reasons:
        guard_lib.emit({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Orchestrator rules: " + "; ".join(reasons) + ".",
        }})


if __name__ == "__main__":
    guard_lib.run_safely(main)
