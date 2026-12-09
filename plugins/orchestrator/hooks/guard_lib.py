"""Shared helpers for the orchestrator command hooks (Python 3 standard library only).

Every hook calls `gate(hook_name)` first. It returns the parsed stdin JSON, or None
when the hook must do nothing: bad input, no marker for the session, or the hook is
switched off in the config file. A hook never raises into the harness: wrap `main`
in `run_safely`.

State lives in ORCHESTRATOR_STATE_DIR (default ~/.claude/orchestrator-state, see
scripts/orch_state.py, the one module that knows the folder):
  sessions/<session_id>   marker written by scripts/sweep.sh at orchestrator launch; every hook
                          run refreshes its mtime, and a marker untouched for 7 days expires
  config.json             optional settings, see references/hooks.md
  stop_watch.json         per session: time and hash of the last Stop notice
"""

import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
from orch_state import load_config, state_dir, write_json_atomic  # noqa: E402,F401

MARKER_MAX_AGE = 7 * 24 * 3600
DEFAULT_WRITING_AGENTS = ["orchestrator:worker", "general-purpose"]


def safe_id(session_id):
    return re.sub(r"[^A-Za-z0-9_-]", "", str(session_id or ""))


def prune_markers(now=None):
    """Delete session markers older than seven days. Best effort."""
    folder = os.path.join(state_dir(), "sessions")
    now = now or time.time()
    try:
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if now - os.path.getmtime(path) > MARKER_MAX_AGE:
                os.remove(path)
    except OSError:
        pass


def has_marker(session_id):
    sid = safe_id(session_id)
    if not sid:
        return False
    path = os.path.join(state_dir(), "sessions", sid)
    try:
        if time.time() - os.path.getmtime(path) > MARKER_MAX_AGE:
            return False
    except OSError:
        return False
    try:
        os.utime(path)  # each hook run keeps a long session alive; only an idle marker expires
    except OSError:
        pass
    return True


def plugin_name(root):
    """The plugin name from .claude-plugin/plugin.json. The folder name is a version in the cache."""
    try:
        with open(os.path.join(root, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
            name = json.load(f).get("name")
        if isinstance(name, str) and name:
            return name
    except (OSError, ValueError, AttributeError):
        pass
    return os.path.basename(os.path.normpath(root))


def hook_enabled(cfg, name):
    """Config key `<name>` is true unless it is set to false."""
    return cfg.get(name, True) is not False


def writing_agents(cfg):
    value = cfg.get("writing_agents")
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    return DEFAULT_WRITING_AGENTS


def gate(name, stdin=None, require_marker=True):
    """Parsed hook input when this hook should act, else None.

    require_marker=False leaves the marker check to the caller (SubagentStop)."""
    try:
        data = json.loads((stdin if stdin is not None else sys.stdin).read() or "{}")
    except ValueError:
        return None
    if not isinstance(data, dict) or (require_marker and not has_marker(data.get("session_id"))):
        return None
    if not hook_enabled(load_config(), name):
        return None
    return data


def run_safely(main):
    """Run main(); any error exits 0 so a hook bug never blocks the session."""
    try:
        main()
    except Exception:  # noqa: BLE001 - a hook must fail open
        pass
    sys.exit(0)


def emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.write("\n")
