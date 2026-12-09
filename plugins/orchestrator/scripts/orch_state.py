"""The one place that knows where the orchestrator keeps its state.

Hooks (hooks/*.py) and scripts (scripts/*.py) import this module. sweep.sh runs it
(`python3 -I orch_state.py` prints the folder). State lives in ORCHESTRATOR_STATE_DIR,
default ~/.claude/orchestrator-state.
"""

import json
import os
import subprocess
import tempfile


def state_dir():
    return os.environ.get("ORCHESTRATOR_STATE_DIR") or os.path.expanduser("~/.claude/orchestrator-state")


def load_config():
    """The optional config.json as a dict. A missing or broken file gives {}."""
    try:
        with open(os.path.join(state_dir(), "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def gh(args, timeout=30):
    """Run `gh` and return stdout. A failure raises RuntimeError with the first stderr line."""
    p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip().splitlines()[0] if p.stderr.strip() else "gh failed")
    return p.stdout


def repo_slug(explicit, run=None):
    """OWNER/NAME: the explicit value, else the repo of the current folder."""
    if explicit:
        return explicit
    return (run or gh)(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]).strip()


def write_json_atomic(path, obj):
    """Write JSON to a temp file in the same folder, then os.replace it into place."""
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


if __name__ == "__main__":
    print(state_dir())
