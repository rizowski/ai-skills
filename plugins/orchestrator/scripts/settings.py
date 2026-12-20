#!/usr/bin/env python3
"""The orchestrator's model settings: which model each kind of agent task uses.

Run with `python3 -I settings.py [--project PATH]`. Standard library only. It prints the
merged settings and where each value came from (default, user or project).

Files, lowest priority first:
  built-in defaults (DEFAULTS below, the one place that holds them)
  ~/.claude/orchestrator-settings.json                  user level
  <main checkout>/.claude/orchestrator-settings.json    project level

The main checkout is the first `worktree` line of `git worktree list --porcelain`, the same
project rule as the priorities file. A missing file means no override. A file that is not
valid JSON, an unknown key or role, or a value of the wrong type raises SettingsError: there
is no silent fallback. Hooks and scripts import `load` and `model_for` from this module.
"""

import argparse
import json
import os
import subprocess
import sys

FILE_NAME = "orchestrator-settings.json"
SOURCES = ("default", "user", "project")

DEFAULTS = {
    "models": {
        "lookup": "haiku",
        "worker": "sonnet",
        "review": "sonnet",
        "fix": "sonnet",
        "escalation": "opus",
        "oneWayDoor": "opus",
    },
    "handoff": {"name": None, "skill": None, "roles": []},
}
ROLES = tuple(DEFAULTS["models"])
MODEL_ALIASES = ("haiku", "sonnet", "opus", "fable")
MODEL_PREFIX = "claude-"
FALLBACK_ROLES = ("escalation", "oneWayDoor")  # fallbacks of a handoff: always Claude models


def is_claude_model(value):
    return value in MODEL_ALIASES or value.startswith(MODEL_PREFIX)


class SettingsError(ValueError):
    """A settings file is broken. The message names the file and the problem."""


def main_checkout(cwd):
    """The first worktree of the repo at cwd (the main checkout), else cwd itself."""
    cwd = os.path.abspath(cwd or os.getcwd())
    try:
        p = subprocess.run(["git", "-C", cwd, "worktree", "list", "--porcelain"],
                           capture_output=True, text=True, timeout=10)
        if p.returncode == 0:
            for line in p.stdout.splitlines():
                if line.startswith("worktree "):
                    return line[len("worktree "):]
    except (OSError, subprocess.SubprocessError):
        pass
    return cwd


def settings_paths(project, home=None):
    """[(source, path)] for the user and project files."""
    home = home or os.path.expanduser("~")
    return [("user", os.path.join(home, ".claude", FILE_NAME)),
            ("project", os.path.join(main_checkout(project), ".claude", FILE_NAME))]


def _fail(path, message):
    raise SettingsError("%s: %s" % (path, message))


def _section(path, data, name):
    """The object at data[name] ({} when absent); fails when it is not an object."""
    value = data.get(name, {})
    if not isinstance(value, dict):
        _fail(path, '"%s" must be an object' % name)
    return value


def read_file(path):
    """The validated content of one settings file, or {} when the file does not exist."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:  # UnicodeDecodeError is a ValueError
        _fail(path, "cannot read it as JSON (%s)" % e)
    if not isinstance(data, dict):
        _fail(path, "the top level must be a JSON object")
    for key in data:
        if key not in DEFAULTS:
            _fail(path, "unknown key %r (allowed: %s)" % (key, ", ".join(DEFAULTS)))
    models = _section(path, data, "models")
    for role, value in models.items():
        if role not in ROLES:
            _fail(path, "unknown role %r in \"models\" (allowed: %s)" % (role, ", ".join(ROLES)))
        if not isinstance(value, str) or not value.strip():
            _fail(path, 'the model for role %r must be a non-empty string' % role)
        value = models[role] = value.strip()
    handoff = _section(path, data, "handoff")
    for key in handoff:
        if key not in DEFAULTS["handoff"]:
            _fail(path, 'unknown key %r in "handoff" (allowed: %s)' % (key, ", ".join(DEFAULTS["handoff"])))
    name = handoff.get("name")
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            _fail(path, '"handoff.name" must be a non-empty string or null')
        name = handoff["name"] = name.strip()
        if is_claude_model(name):
            _fail(path, '"handoff.name" %r is a Claude model name; use the name of the handoff worker' % name)
    skill = handoff.get("skill")
    if skill is not None and (not isinstance(skill, str) or not skill.strip()):
        _fail(path, '"handoff.skill" must be a non-empty string or null')
    roles = handoff.get("roles", [])
    if not isinstance(roles, list) or any(not isinstance(r, str) for r in roles):
        _fail(path, '"handoff.roles" must be a list of role names')
    for r in roles:
        if r not in ROLES:
            _fail(path, "unknown role %r in \"handoff.roles\" (allowed: %s)" % (r, ", ".join(ROLES)))
    return data


def load(project=None, home=None):
    """{"models": {role: (value, source)}, "handoff": {key: (value, source)}}.

    Project keys beat user keys, which beat the defaults. Raises SettingsError."""
    merged = {section: {k: (v, "default") for k, v in values.items()}
              for section, values in DEFAULTS.items()}
    paths = settings_paths(project, home)
    for source, path in paths:
        data = read_file(path)
        for section in DEFAULTS:
            for key, value in (data.get(section) or {}).items():
                merged[section][key] = (value, source)
    where = " or ".join(p for _, p in paths)
    name, skill = merged["handoff"]["name"][0], merged["handoff"]["skill"][0]
    if merged["handoff"]["roles"][0] and not skill:
        _fail(where, '"handoff.roles" needs "handoff.skill": roles without a skill do nothing')
    for role, (value, _) in merged["models"].items():
        if is_claude_model(value):
            continue
        if role in FALLBACK_ROLES:
            _fail(where, "the model %r for role %r must be a Claude model: it is the fallback of a handoff" % (value, role))
        if value != name:
            _fail(where, "the model %r for role %r is not valid (allowed: %s, a name that starts with %s, or the \"handoff.name\")"
                  % (value, role, ", ".join(MODEL_ALIASES), MODEL_PREFIX))
        if not skill:
            _fail(where, "the model %r for role %r is the handoff name, which needs \"handoff.skill\"" % (value, role))
    return merged


def model_for(role, project=None, home=None):
    """The model name that the settings give to a role."""
    if role not in ROLES:
        raise SettingsError("unknown role %r (allowed: %s)" % (role, ", ".join(ROLES)))
    return load(project, home)["models"][role][0]


def handoff_for(role, merged):
    """(handoff skill or None, fallback model) for a role.

    A role is handed off when "handoff.roles" lists it or its model is "handoff.name". When the
    model is the handoff name, the fallback is the `escalation` model; otherwise it is the
    role's own model. Not handed off: (None, the role's model).

    For `review` the second value is not a fallback: it is the model of the Claude runner that
    always runs `/code-review` and `/simplify` after the handoff review."""
    model = merged["models"][role][0]
    name = merged["handoff"]["name"][0]
    if model == name and name:
        return merged["handoff"]["skill"][0], merged["models"]["escalation"][0]
    if role in merged["handoff"]["roles"][0]:
        return merged["handoff"]["skill"][0], model
    return None, model


def render(merged):
    lines = ["MODEL SETTINGS (role: model, source)"]
    for role in ROLES:
        value, source = merged["models"][role]
        lines.append("  %-12s %-14s %s" % (role, value, source))
    name, name_src = merged["handoff"]["name"]
    skill, skill_src = merged["handoff"]["skill"]
    roles, roles_src = merged["handoff"]["roles"]
    lines.append("HANDOFF (a skill tried first for these roles; the role's model is the fallback)")
    lines.append("  %-12s %-14s %s" % ("name", name or "none", name_src))
    lines.append("  %-12s %-14s %s" % ("skill", skill or "none", skill_src))
    lines.append("  %-12s %-14s %s" % ("roles", ",".join(roles) or "none", roles_src))
    handed = [(r,) + handoff_for(r, merged) for r in ROLES if handoff_for(r, merged)[0]]
    for role, hskill, fallback in handed:
        if role == "review":  # not a fallback: the Claude review runner always runs after the handoff review
            lines.append("  %-12s -> %s, then always the Claude review runner on %s" % (role, hskill, fallback))
        else:
            lines.append("  %-12s -> %s, fallback %s" % (role, hskill, fallback))
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description="Print the merged orchestrator model settings.")
    p.add_argument("--project", default=None, help="a folder in the project (default: the current folder)")
    args = p.parse_args(argv)
    try:
        print(render(load(args.project)))
    except SettingsError as e:
        sys.stderr.write("orchestrator settings error: %s\n" % e)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
