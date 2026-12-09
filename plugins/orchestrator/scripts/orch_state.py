"""The one place that knows where the orchestrator keeps its state.

Hooks (hooks/*.py) and scripts (scripts/*.py) import this module. sweep.sh runs it
(`python3 -I orch_state.py` prints the folder). State lives in ORCHESTRATOR_STATE_DIR,
default ~/.claude/orchestrator-state.
"""

import json
import os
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
