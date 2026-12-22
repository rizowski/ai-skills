#!/usr/bin/env python3
"""The orchestrator's model settings: which model each role uses.

Run with `python3 -I settings.py [--project PATH]`. Standard library only. It prints the
merged settings and where each value came from (default, user or project).

Files, lowest priority first:
  built-in defaults (DEFAULTS below, the one place that holds them)
  ~/.claude/orchestrator-settings.json                  user level
  <main checkout>/.claude/orchestrator-settings.json    project level

The main checkout is the first `worktree` line of `git worktree list --porcelain`, the same
project rule as the priorities file. A missing file means no override. A file that is not
valid JSON, an unknown key, a bad role name, a value of the wrong type, two role names that
differ only in case, or a "claude-" model id that names no family (haiku, sonnet, opus,
fable) raises SettingsError: there is no silent fallback.

Roles are the built-in ones in DEFAULTS["models"] and any other name in "models" (letters,
digits, "-" and "_"). The roles in CLAUDE_ONLY_ROLES must be Claude models and cannot be
handed off. Every other role may use "handoff.name" as its model or be in "handoff.roles".

Hooks and scripts import `load`, `resolve`, `model_for` and `agent_alias` from this module.
`resolve` gives (handoff skill or None, Claude model) for a role: for a role whose model is
the handoff name, the model is the `fallback` model. `model_for` gives just that model, and
`agent_alias` gives the name that the Agent tool takes for it.
"""

import argparse
import json
import os
import re
import subprocess
import sys

FILE_NAME = "orchestrator-settings.json"
SOURCES = ("default", "user", "project")

DEFAULTS = {
    "models": {
        "lookup": "haiku",
        "worker": "sonnet",
        "review": "sonnet",
        "prReview": "opus",
        "fix": "sonnet",
        "escalation": "opus",
        "oneWayDoor": "opus",
        "fallback": "sonnet",
        "orchestrator": "opus",
        "advisor": "fable",
    },
    "handoff": {"name": None, "skill": None, "roles": []},
}
MODEL_ALIASES = ("haiku", "sonnet", "opus", "fable")  # the only values the Agent tool takes
MODEL_PREFIX = "claude-"
ROLE_NAME = re.compile(r"[A-Za-z0-9_-]+")
CLAUDE_ONLY_ROLES = ("prReview", "escalation", "oneWayDoor", "fallback", "orchestrator", "advisor")


def is_claude_model(value):
    return value in MODEL_ALIASES or value.startswith(MODEL_PREFIX)


def agent_alias(model):
    """The alias of the model's family ("claude-opus-5-6" gives "opus"), else the model itself."""
    return next((part for part in re.split(r"[^a-z]+", model.lower()) if part in MODEL_ALIASES), model)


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
        if not ROLE_NAME.fullmatch(role):
            _fail(path, 'bad role name %r in "models" (use letters, digits, "-" and "_")' % role)
        if not isinstance(value, str) or not value.strip():
            _fail(path, 'the model for role %r must be a non-empty string' % role)
        value = models[role] = value.strip()
        if value.startswith(MODEL_PREFIX) and agent_alias(value) not in MODEL_ALIASES:
            _fail(path, "the model %r for role %r names no family (%s), so no agent can start on it"
                  % (value, role, ", ".join(MODEL_ALIASES)))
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
    return data


def _check_role_case(models, paths):
    """Fail on two role names that differ only in case: `Role:` lines ignore case, and a
    misspelt built-in role would be a new role that changes nothing."""
    seen = {}
    for role, (_, source) in models.items():  # the built-in roles come first
        other = seen.setdefault(role.lower(), role)
        if other == role:
            continue
        if other in DEFAULTS["models"]:
            _fail(paths[source], 'unknown role %r in "models": write "%s"' % (role, other))
        files = dict.fromkeys(paths[s] for s in (models[other][1], source))
        _fail(" and ".join(files), "the role names %r and %r differ only in case: keep one" % (other, role))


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
    _check_role_case(merged["models"], dict(paths))
    for role in merged["handoff"]["roles"][0]:  # here, because another file may add the role
        if role not in merged["models"]:
            _fail(where, "unknown role %r in \"handoff.roles\" (allowed: %s)" % (role, ", ".join(merged["models"])))
        if role in CLAUDE_ONLY_ROLES:
            _fail(where, "the role %r in \"handoff.roles\" must stay a Claude session, so it cannot be handed off" % role)
    name, skill = merged["handoff"]["name"][0], merged["handoff"]["skill"][0]
    if merged["handoff"]["roles"][0] and not skill:
        _fail(where, '"handoff.roles" needs "handoff.skill": roles without a skill do nothing')
    if name and not skill:
        _fail(where, '"handoff.name" needs "handoff.skill": the name alone tells nobody how to hand off')
    for role, (value, _) in merged["models"].items():
        if is_claude_model(value):
            continue
        if role in CLAUDE_ONLY_ROLES:
            _fail(where, "the model %r for role %r must be a Claude model (the roles %s cannot use the \"handoff.name\")"
                  % (value, role, ", ".join(CLAUDE_ONLY_ROLES)))
        if value != name:
            _fail(where, "the model %r for role %r is not valid (allowed: %s, a name that starts with %s, or the \"handoff.name\")"
                  % (value, role, ", ".join(MODEL_ALIASES), MODEL_PREFIX))
    return merged


def resolve(role, merged):
    """(handoff skill or None, Claude model) for a role.

    A role is handed off when "handoff.roles" lists it or its model is "handoff.name". When the
    model is the handoff name, the model to fall back on is the `fallback` model; otherwise it
    is the role's own model. Not handed off: (None, the role's model)."""
    if role not in merged["models"]:
        raise SettingsError("unknown role %r (allowed: %s)" % (role, ", ".join(merged["models"])))
    model = merged["models"][role][0]
    if model == merged["handoff"]["name"][0]:
        return merged["handoff"]["skill"][0], merged["models"]["fallback"][0]
    if role in merged["handoff"]["roles"][0]:
        return merged["handoff"]["skill"][0], model
    return None, model


def model_for(role, project=None, home=None):
    """The Claude model for a role: its own model, or the `fallback` model when its model is
    the handoff name."""
    return resolve(role, load(project, home))[1]


def render(merged):
    lines = ["MODEL SETTINGS (role: model, source)"]
    for role, (value, source) in merged["models"].items():
        custom = "" if role in DEFAULTS["models"] else " (custom role)"
        lines.append("  %-12s %-14s %s%s" % (role, value, source, custom))
    name, name_src = merged["handoff"]["name"]
    skill, skill_src = merged["handoff"]["skill"]
    roles, roles_src = merged["handoff"]["roles"]
    lines.append("HANDOFF (a skill tried first for a handed-off role; then the fallback model)")
    lines.append("  %-12s %-14s %s" % ("name", name or "none", name_src))
    lines.append("  %-12s %-14s %s" % ("skill", skill or "none", skill_src))
    lines.append("  %-12s %-14s %s" % ("roles", ",".join(roles) or "none", roles_src))
    for role in merged["models"]:
        hskill, fallback = resolve(role, merged)
        if hskill:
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
