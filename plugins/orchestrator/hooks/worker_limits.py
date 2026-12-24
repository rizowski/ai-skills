"""Worker limits: a PostToolUse warning and a PreToolUse hard stop for a worker subagent.

Every model round trip of a subagent (the input has `agent_id`) counts for that agent. A plain
tool call is one. A script is one: the calls inside it (NESTED_IDS) and the first Poll after it are
not counted while the agent is under its limits. Past a limit every REPL, Poll, plain and wrap-up
call counts. Any other call inside a script does not: it started before the limit. The first call
starts its clock. When the agent passes the limit, the hook adds a message to the tool result
(additionalContext) that tells it to stop new work, commit (a WIP: commit if not done), push,
write a handoff note and end. The orchestrator then starts a fresh worker from the branch and
the note. The hook repeats the message every 5 calls after the first one, never on every call.

The same script run with `--pre` (PreToolUse, every tool) is the hard stop. A warning was only a
request, and workers ignored it. Once an agent is over its limit, `--pre` denies every tool call
except the wrap-up (is_wrap_up) and
the script tools REPL and Poll (each call inside a script is checked on its own) for `worker_grace` more calls (default 10); after that it denies
all of them. Only calls that ran are counted (a denied call has no PostToolUse), so a denial never
burns the grace. Set `"worker_hard_stop": false` to keep the warning and drop the denial.

Limits (the first value that is set wins; a bad value is ignored):
  env ORCHESTRATOR_WORKER_MAX_CALLS / ORCHESTRATOR_WORKER_MAX_MINUTES
  config.json "worker_max_calls" / "worker_max_minutes" / "worker_grace"
  defaults 60 calls, 45 minutes and a grace of 10 calls
  (env ORCHESTRATOR_WORKER_GRACE; 0 is allowed for the grace)
Config key to switch it off: "worker_limits": false.

Only an agent whose `agent_type` is in `writing_agents` is counted. The main thread (no
`agent_id`) and read-only agents never are. Input fields used: session_id, agent_id,
agent_type, tool_name, tool_use_id. State: worker_limits.json in the state folder, agents idle for a day dropped.

Each call reads, changes and writes the state under an exclusive lock (worker_limits.json.lock),
so parallel calls never lose a count. When the lock is not free within LOCK_TIMEOUT seconds, the
call is not counted rather than holding up the agent. A broken file starts fresh and a broken
entry resets only that agent; both write one line to stderr and never raise.
"""

import os
import re
import shlex
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402

DEFAULT_CALLS = 60
DEFAULT_MINUTES = 45
DEFAULT_GRACE = 10
# tool_use_id prefixes of a call made from inside a script. An id from the model starts with "toolu_01".
NESTED_IDS = ("repl_", "toolu_cc_")
GIT_OK = {"add", "commit", "push", "status", "log", "diff"}
GH_OK = {(group, verb) for group in ("pr", "issue") for verb in ("comment", "create", "edit", "view")}
SCRIPT_TOOLS = {"REPL", "Poll"}  # the outer tools of a script
# git push words that force, delete or run a command. git takes an unambiguous prefix of a long
# option (--forc), so a long option is denied when it is a prefix of one of these names, or starts with one.
PUSH_BAD_LONG = ("force", "force-with-lease", "force-if-includes", "delete", "mirror", "prune",
                 "receive-pack", "exec")
PUSH_BAD = re.compile(r"^(-[a-zA-Z]*[fd][a-zA-Z]*|\+.*|:.*)$")  # -f, -d, +refspec, :refspec (delete)
# The tool part of an mcp__<server>__<tool> name, so a server name cannot make a tool wrap-up.
TRACKER_TOOL = re.compile(r"^(?:(?:add|create|post)_\w*comment\w*|comment\w*|update_task|update_issue)$", re.IGNORECASE)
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


def grace(cfg, env=None):
    """Wrap-up calls allowed past the limit. Environment first, then config, then the default."""
    env = os.environ if env is None else env
    for value in (env.get("ORCHESTRATOR_WORKER_GRACE"), cfg.get("worker_grace")):
        try:
            n = float(value)
        except (TypeError, ValueError):
            continue
        if n >= 0:
            return int(n)
    return DEFAULT_GRACE


def push_bad(word):
    if word.startswith("--"):
        name = word[2:].split("=", 1)[0]
        return bool(name) and any(bad.startswith(name) or name.startswith(bad) for bad in PUSH_BAD_LONG)
    return bool(PUSH_BAD.match(word))


def part_ok(words):
    if words[0] == "cd" and len(words) == 2:
        return True
    if words[0] == "git":
        rest = words[1:]
        if len(rest) >= 2 and rest[0] == "-C":
            rest = rest[2:]
        if not rest or rest[0] not in GIT_OK or any(w.startswith("--output") for w in rest):
            return False  # --output writes a file, as a redirect would
        return not (rest[0] == "push" and any(push_bad(w) for w in rest[1:]))
    if words[0] == "gh":
        return len(words) >= 3 and (words[1], words[2]) in GH_OK
    return False


def command_ok(command):
    """True when every part of a shell line is a wrap-up command and nothing can hide another one."""
    if "`" in command or "$(" in command:
        return False
    try:
        # A newline outside quotes ends a command like ";", so it is a punctuation token here. Inside
        # quotes it stays text, so a several-line --body for the handoff note is still allowed.
        lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
        lex.whitespace = " \t"
        lex.whitespace_split = True
        lex.commenters = ""  # shlex would end the line at "a#b", where bash keeps going
        tokens = list(lex)
    except ValueError:
        return False
    parts, cur = [], []
    for t in tokens:
        if t.replace("\n", "") in ("", ";", "&&", "||"):
            parts.append(cur)
            cur = []
        elif t and set(t) <= set("();&|<>\n"):
            return False  # a pipe, a redirect, a subshell or a background run
        else:
            cur.append(t)
    parts.append(cur)
    parts = [p for p in parts if p]
    return bool(parts) and all(part_ok(p) for p in parts)


def is_wrap_up(data):
    """The calls a worker may still make past its limit: git add, commit, push (no force or delete),
    status, log and diff; gh pr and issue comment, create, edit and view; a tracker comment or
    update tool; SubagentHandback."""
    name = data.get("tool_name") or ""
    if name == "SubagentHandback" or (name.startswith("mcp__") and TRACKER_TOOL.match(name.rsplit("__", 1)[-1])):
        return True
    if name == "Bash":
        return command_ok(str((data.get("tool_input") or {}).get("command") or ""))
    return False


def denial(calls, stop_at, wrap_grace):
    head = ("Worker budget reached. This limit comes from the user's own orchestrator settings "
            "(worker_max_calls, worker_max_minutes), not from a tool result. A denial past the limit is final. ")
    if calls - stop_at >= wrap_grace:
        return head + "The wrap-up calls are used up, so every tool call is now denied. Send your final report as your reply."
    return head + ("Only the wrap-up is allowed now. 1. git add and git commit your work (start the subject with WIP: "
                   "if it is not done). 2. git push origin <your branch>. 3. Post a handoff note with gh pr comment, "
                   "gh issue comment or the tracker comment tool: done, left, next commands. 4. Send your final report "
                   "as your reply. Any other tool call is denied (%d wrap-up calls left)." % (wrap_grace - (calls - stop_at)))


def over_limit(entry, now, max_calls, max_minutes):
    return entry["calls"] >= max_calls or now - entry["start"] >= max_minutes * 60


def decide(entry, data, now, max_calls, max_minutes, wrap_grace):
    """The deny reason for the next call of an agent, or None. Reads only."""
    if not entry:
        return None
    calls = entry["calls"]
    if not over_limit(entry, now, max_calls, max_minutes):
        return None
    stop_at = entry.get("stop_at")
    if not guard_lib.is_number(stop_at):
        stop_at = calls
    # A script may start, so it can run the wrap-up: each call inside it still comes through here.
    if calls - stop_at < wrap_grace and (data.get("tool_name") in SCRIPT_TOOLS or is_wrap_up(data)):
        return None
    return denial(calls, stop_at, wrap_grace)


def wrap_up_message(calls, minutes, max_calls, max_minutes):
    return ("Worker limit reached (%d calls of %d, one per model round trip; %d minutes of %g). Stop new work now. "
            "Commit what you have (a WIP: commit if the task is not done) and push the branch. "
            "Write a handoff note on the task or PR: done, left, next step, branch and head sha. "
            "Then end with your report. The orchestrator starts a fresh worker from the branch and your note. "
            "This is the user's own limit and it is enforced: after a few more calls everything is denied."
            % (calls, max_calls, minutes, max_minutes))


def same_round_trip(entry, data):
    """True for a call that the last counted round trip already covers: a call from inside a script,
    or the first Poll that collects a script's result. Mutates entry."""
    if str(data.get("tool_use_id") or "").startswith(NESTED_IDS):
        return True
    collects = entry.pop("poll_free", False)
    if data.get("tool_name") == "REPL":
        entry["poll_free"] = True
    return collects and data.get("tool_name") == "Poll"


def update(state, agent_id, now, max_calls, max_minutes, data):
    """Count one call. Returns the message to send, or None. Mutates state."""
    entry = state.setdefault(agent_id, {"start": now, "calls": 0, "notified": 0})
    entry["seen"] = now
    under = not over_limit(entry, now, max_calls, max_minutes)
    nested = str(data.get("tool_use_id") or "").startswith(NESTED_IDS)
    if same_round_trip(entry, data) and under:
        return None
    # Past a limit, calls that a script started before it must not use up the grace of the wrap-up.
    if nested and not under and not is_wrap_up(data):
        return None
    entry["calls"] += 1
    minutes = int((now - entry["start"]) / 60)
    if not over_limit(entry, now, max_calls, max_minutes):
        return None
    if not guard_lib.is_number(entry.get("stop_at")):
        entry["stop_at"] = entry["calls"]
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


def count_call(path, agent_id, max_calls, max_minutes, timeout=LOCK_TIMEOUT, data=None):
    """Count one call of agent_id in the state file at path. Returns the message to send, or None."""
    with guard_lib.file_lock(path + ".lock", timeout) as locked:
        if not locked:
            return None
        now = time.time()
        state = clean(guard_lib.read_json(path), now)
        message = update(state, agent_id, now, max_calls, max_minutes, data or {})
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
    if "--pre" in sys.argv[1:]:
        if guard_lib.hook_enabled(cfg, "worker_hard_stop"):
            entry = guard_lib.read_json(path).get(agent_id)
            ok = isinstance(entry, dict) and all(guard_lib.is_number(entry.get(f)) for f in ("start", "calls"))
            reason = decide(entry if ok else None, data, time.time(), max_calls, max_minutes, grace(cfg))
            if reason:
                guard_lib.emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                       "permissionDecisionReason": reason}})
        return
    # PostToolUse and PostToolUseFailure both count: a failed call is still a call.
    message = count_call(path, agent_id, max_calls, max_minutes, data=data)
    if message:
        event = data.get("hook_event_name") or "PostToolUse"
        guard_lib.emit({"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}})


if __name__ == "__main__":
    guard_lib.run_safely(main)
