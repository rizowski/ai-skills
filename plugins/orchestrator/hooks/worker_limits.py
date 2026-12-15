"""PostToolUse hook: tell a worker subagent that it reached its time or tool-call limit.

Every tool call of a subagent (the input has `agent_id`) counts for that agent. The first call
starts its clock. When the agent passes the limit, the hook adds a message to the tool result
(additionalContext) that tells it to stop new work, commit (a WIP: commit if not done), push,
write a handoff note and end. The orchestrator then starts a fresh worker from the branch and
the note. The hook repeats the message every 5 calls after the first one, never on every call.

Limits (the first value that is set wins; a bad value is ignored):
  env ORCHESTRATOR_WORKER_MAX_CALLS / ORCHESTRATOR_WORKER_MAX_MINUTES
  config.json "worker_max_calls" / "worker_max_minutes"
  defaults 60 calls and 45 minutes
Config key to switch it off: "worker_limits": false.

Only an agent whose `agent_type` is in `writing_agents` is counted. The main thread (no
`agent_id`) and read-only agents never are. Input fields used: session_id, agent_id,
agent_type, tool_name. State: worker_limits.json in the state folder, agents idle for a day dropped.

Each call reads, changes and writes the state under an exclusive lock (worker_limits.json.lock),
so parallel calls never lose a count. When the lock is not free within LOCK_TIMEOUT seconds, the
call is not counted rather than holding up the agent. A broken file starts fresh and a broken
entry resets only that agent; both write one line to stderr and never raise.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402

DEFAULT_CALLS = 60
DEFAULT_MINUTES = 45
REPEAT_EVERY = 5
STATE_TTL = 24 * 3600
LOCK_TIMEOUT = 1.0
FIELDS = ("start", "calls", "notified", "seen")


def positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def limits(cfg, env=None):
    """(max calls, max minutes). Environment first, then config, then the defaults."""
    env = os.environ if env is None else env
    calls = positive(env.get("ORCHESTRATOR_WORKER_MAX_CALLS")) or positive(cfg.get("worker_max_calls")) or DEFAULT_CALLS
    minutes = (positive(env.get("ORCHESTRATOR_WORKER_MAX_MINUTES")) or positive(cfg.get("worker_max_minutes"))
               or DEFAULT_MINUTES)
    return int(calls), minutes


def wrap_up_message(calls, minutes, max_calls, max_minutes):
    return ("Worker limit reached (%d tool calls of %d, %d minutes of %g). Stop new work now. "
            "Commit what you have (a WIP: commit if the task is not done) and push the branch. "
            "Write a handoff note on the task or PR: done, left, next step, branch and head sha. "
            "Then end with your report. The orchestrator starts a fresh worker from the branch and your note."
            % (calls, max_calls, minutes, max_minutes))


def update(state, agent_id, now, max_calls, max_minutes):
    """Count one call. Returns the message to send, or None. Mutates state."""
    entry = state.setdefault(agent_id, {"start": now, "calls": 0, "notified": 0})
    entry["calls"] += 1
    entry["seen"] = now
    minutes = int((now - entry["start"]) / 60)
    over = entry["calls"] >= max_calls or (now - entry["start"]) >= max_minutes * 60
    if not over:
        return None
    if entry["notified"] and entry["calls"] - entry["notified"] < REPEAT_EVERY:
        return None
    entry["notified"] = entry["calls"]
    return wrap_up_message(entry["calls"], minutes, max_calls, max_minutes)


def clean(state, now):
    """Drop entries of the wrong shape (one stderr line) and agents idle for STATE_TTL."""
    bad = [k for k, v in state.items() if not (isinstance(v, dict) and all(guard_lib.is_number(v.get(f)) for f in FIELDS))]
    if bad:
        guard_lib.warn("worker_limits.json: reset %d bad entries: %s" % (len(bad), ", ".join(sorted(bad))[:200]))
    good = {k: v for k, v in state.items() if k not in bad}
    return guard_lib.prune_state(good, now, STATE_TTL, "seen")


def count_call(path, agent_id, max_calls, max_minutes, timeout=LOCK_TIMEOUT):
    """Count one call of agent_id in the state file at path. Returns the message to send, or None."""
    with guard_lib.file_lock(path + ".lock", timeout) as locked:
        if not locked:
            return None
        now = time.time()
        state = clean(guard_lib.read_json(path), now)
        message = update(state, agent_id, now, max_calls, max_minutes)
        guard_lib.write_json_atomic(path, state)
    return message


def main():
    data = guard_lib.gate("worker_limits")
    agent_id = guard_lib.safe_id(data.get("agent_id")) if data else ""
    if not agent_id:
        return
    cfg = guard_lib.load_config()
    agent_type = data.get("agent_type")
    if not agent_type or agent_type not in guard_lib.writing_agents(cfg):
        return
    max_calls, max_minutes = limits(cfg)
    path = os.path.join(guard_lib.state_dir(), "worker_limits.json")
    message = count_call(path, agent_id, max_calls, max_minutes)
    if message:
        guard_lib.emit({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": message}})


if __name__ == "__main__":
    guard_lib.run_safely(main)
