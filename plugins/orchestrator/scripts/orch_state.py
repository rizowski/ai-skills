"""The one place that knows where the orchestrator keeps its state.

Hooks (hooks/*.py) and scripts (scripts/*.py) import this module. sweep.sh runs it
(`python3 -I orch_state.py` prints the folder). State lives in ORCHESTRATOR_STATE_DIR,
default ~/.claude/orchestrator-state.
"""

import contextlib
import json
import os
import subprocess
import tempfile
import time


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
    """Run `gh` and return stdout. A failure raises RuntimeError with the first stderr line.

    ORCHESTRATOR_GH names another program to run, for tests."""
    p = subprocess.run([os.environ.get("ORCHESTRATOR_GH") or "gh", *args], capture_output=True, text=True,
                       timeout=timeout)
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


def project_slug(cwd):
    """The file name for the repo at cwd: the path of its main checkout with / replaced by -."""
    import settings  # here, so hooks that only need the state folder do not load it

    return settings.main_checkout(cwd).replace("/", "-")


@contextlib.contextmanager
def file_lock(path, timeout):
    """Hold an exclusive flock on the file at path (created if missing).

    Yields True with the lock held, or False when the lock is not free within timeout seconds."""
    import fcntl  # POSIX only; imported here so the other helpers still load elsewhere

    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.01)
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


if __name__ == "__main__":
    print(state_dir())
