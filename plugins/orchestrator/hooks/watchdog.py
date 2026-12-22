#!/usr/bin/env python3
"""Stop hook, run in the background (asyncRewake): watch the user's PRs and wake the idle session for news.

One instance per session. Every poll marks reviewed PRs ready (pr_ready) and looks for
  - a PR that left draft, merged (opens a landing in the ledger) or closed
  - a failed check, a merge conflict, or review activity by someone other than the viewer
  - a PR put back in draft after it was marked ready
  - a PR with the same blocker for 60 minutes, or ready and still a draft because `gh pr ready`\n    keeps failing; repeats double up to 4 hours
  - `gh` failing 10 polls in a row (once per outage)
News goes to stderr with exit 2, which wakes the session; the next Stop starts the watchdog
again. It exits 0 when claude is gone, the marker is removed, or anything here fails, so a bug
never wakes the session in a loop.

State is in watchdog/ in the state folder: <session>.json (what was already seen and said),
<session>.lock, and per repo a .lock (one poll at a time) and a .sweep stamp.
Config key to switch it off: "watchdog": false ("stop_watch": false does the same).
Environment: ORCHESTRATOR_WATCHDOG_POLL and ORCHESTRATOR_WATCHDOG_RECYCLE (seconds),
ORCHESTRATOR_GH (the gh program).
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import guard_lib  # noqa: E402  (also puts scripts/ on sys.path)
import orch_state  # noqa: E402
import pr_ready  # noqa: E402
import pr_watch  # noqa: E402
import settings  # noqa: E402
from ledger import Ledger  # noqa: E402

POLL = 60
RECYCLE = 1800
STALL = 3600
STALL_CAP = 4 * 3600
STUCK = "ready draft"  # the stall of a PR that is ready but that promote() cannot take out of draft
REPEAT_GAP = 3600  # the same news is not said twice within this time
OUTAGE = 10
SWEEP_GAP = 3600
SWEEP_BUDGET = 60
STATE_MAX_AGE = 7 * 24 * 3600
WAKE_CODES = (10, 11, 12, 15)  # merged and closed come from the ledger, see _finished


def repo_path(cwd, suffix):
    return os.path.join(guard_lib.state_dir(), "watchdog", "%s.%s" % (orch_state.project_slug(cwd), suffix))


def run_sweep(cwd):
    """Remove stale agent worktrees. A failure, such as a sweep without --stale, is ignored."""
    script = os.path.join(os.path.dirname(HERE), "scripts", "worktree_sweep.py")
    try:
        subprocess.run([sys.executable, "-I", script, "--stale", "1", "--apply", "--quiet",
                        "--budget", str(SWEEP_BUDGET)],
                       cwd=cwd, capture_output=True, timeout=2 * SWEEP_BUDGET)
    except (OSError, subprocess.SubprocessError):
        pass


def _sweep_is_due(cwd, now):
    stamp = repo_path(cwd, "sweep")
    with orch_state.file_lock(stamp + ".lock", 0) as locked:
        if not locked:
            return False
        last = guard_lib.read_json(stamp).get("at")
        if guard_lib.is_number(last) and 0 <= now - last < SWEEP_GAP:
            return False
        orch_state.write_json_atomic(stamp, {"at": now})
    return True


def _promotion(row):
    text = "#%d is ready to merge: %s" % (row["number"], row["url"])
    return text + (". Risk: %s" % " ".join(row["risk"].split()) if row["risk"] else "")


def _finished(led, slug, open_prs, now):
    """News of tracked PRs that left the open list. The ledger remembers them, so a merge that
    happened while no session ran is still found, and only one session reports it."""
    news = []
    for number, rec in sorted(led.prs().items()):
        if number in open_prs:
            if rec.get("closed"):
                led.set_pr(number, closed=None)  # reopened
            continue
        if rec.get("closed"):
            continue
        try:
            pr = pr_watch.fetch(slug, [number])[number]
        except pr_ready.FAILURES:
            continue
        if pr["state"] == "MERGED":
            # The landing goes first: after a crash in between, add() finds the open item again.
            item = led.add("landing", "#%d merged: follow the deploy, then close its task" % number,
                           ref=pr["url"], now=now)
            led.set_pr(number, closed="merged")
            text = "#%d merged. Follow the deploy, then close its task (%s)." % (number, item["id"])
        elif pr["state"] == "CLOSED":
            led.set_pr(number, closed="closed")
            text = "#%d was closed without merging: %s" % (number, pr["url"])
        else:
            continue
        news.append((text, text))
    return news


def _mute_own(old, new, slug):
    """`old` with the counts of the viewer's own comments, reviews and threads brought up to date."""
    quiet = {}
    for number, before in old.items():
        before, after = dict(before), new.get(number)
        if after is not None:
            for kind in ("comments", "reviews"):
                if after[kind] > before[kind] and after[kind + "_mine"]:
                    before[kind] = after[kind]
            if after["threads"] > before["threads"]:
                try:
                    if pr_watch.newest_thread_is_mine(slug, number):
                        before["threads"] = after["threads"]
                except pr_ready.FAILURES + (TypeError,):
                    pass  # unknown author: report it
        quiet[number] = before
    return quiet


def _changes(state, slug, prs):
    old = {int(n): p for n, p in state.get("snapshot", {}).items()}
    new = {n: dict(p) for n, p in prs.items()}  # a copy: refresh needs the live UNKNOWN
    pr_watch.keep_known_mergeable(old, new)
    state["snapshot"] = new
    news = []
    for code, reason in pr_watch.diff(_mute_own(old, new, slug), new):
        if code in WAKE_CODES:
            pr = new[int(reason.split()[0][1:])]
            text = "%s: %s" % (reason, pr["url"])
            news.append(("%s %s" % (text, pr["sha"]), text))
    return news


def _put_back(state, rows):
    """Tell once that a PR which someone put back in draft will not be marked ready again."""
    told, news = state.setdefault("told_draft", {}), []
    for row in rows:
        number = str(row["number"])
        if not (row["undone"] and row["blocker"] == "ready") or told.get(number) == row["head"]:
            continue
        told[number] = row["head"]
        text = ("#%s is back in draft after it was marked ready, and it will not be marked ready again "
                "unless its review is recorded again (pr_ready.py reviewed): %s" % (number, row["url"]))
        news.append(("%s %s" % (text, row["head"]), text))
    return news


def _stalls(state, led, rows, prs, promoted, now):
    asked = {"held by question %s" % i["id"] for i in led.open_items() if i["kind"] == "question"}
    stalls, news = {}, []
    for row in rows:
        number = str(row["number"])
        entry = state.get("stalls", {}).get(number)
        # One pass of UNKNOWN turns a ready row into "checks running": the stuck draft keeps its clock.
        if (entry and entry["blocker"] == STUCK and not entry.get("unknown") and entry["head"] == row["head"]
                and row["blocker"] == "checks running" and prs[row["number"]]["mergeable"] == "UNKNOWN"):
            stalls[number] = dict(entry, unknown=True)
            continue
        if row["blocker"] == "ready":
            # A draft that someone put back has its own line, and any other ready PR waits for the user.
            if not row["draft"] or row["undone"] or row["number"] in promoted:
                continue
            blocker, mark = STUCK, ("head", row["head"])
        elif row["blocker"] in asked:
            continue
        else:
            blocker, mark = row["blocker"], ("since", row["since"])
        if not entry or entry["blocker"] != blocker or entry.get(mark[0]) != mark[1]:
            entry = {"blocker": blocker, mark[0]: mark[1], "wait": STALL, "next": row["since"] + STALL}
        entry["unknown"] = False
        if now >= entry["next"]:
            if blocker == STUCK:
                text = "#%s is ready but still a draft: `gh pr ready` keeps failing. %s" % (number, row["url"])
                error = led.pr(row["number"]).get("promote_error")
                if error:
                    text += " (last error: %s)" % error[:150]
                news.append(("%s %s" % (text, row["head"]), text))
            else:
                text = "#%s is stalled: %s for %s: %s" % (number, blocker, pr_ready._age(now - row["since"]),
                                                          row["url"])
                news.append((text, text))
            entry["wait"] = min(entry["wait"] * 2, STALL_CAP)
            entry["next"] = now + entry["wait"]
        stalls[number] = entry
    state["stalls"] = stalls
    return news


def _poll(state, now):
    """One look at GitHub, under the repo's lock. Returns [(key, line)]."""
    cwd = state["cwd"]
    with orch_state.file_lock(repo_path(cwd, "lock"), 0) as locked:
        if not locked:
            return []  # another session is polling; the next poll is soon enough
        try:
            slug = state.get("slug") or pr_watch.repo_slug(None)
            prs = pr_watch.fetch(slug, [])
        except pr_ready.FAILURES as e:
            state["failures"] = state.get("failures", 0) + 1
            if state["failures"] != OUTAGE:
                return []
            text = ("gh failed %d times in a row, so pull requests are not watched until it works again: %s"
                    % (OUTAGE, " ".join(str(e).split())))
            return [("%s %s" % (text, now), text)]
        state["slug"], state["failures"] = slug, 0
        prs = {n: p for n, p in prs.items() if p["state"] == "OPEN"}
        rows = pr_ready.refresh(cwd, slug, now, prs=prs)
        led = Ledger(cwd)
        by_number = {r["number"]: r for r in rows}
        promoted = pr_ready.promote(rows)
        news = [("%s %s" % (_promotion(by_number[n]), by_number[n]["head"]), _promotion(by_number[n]))
                for n in promoted]
        news += _finished(led, slug, prs, now)
        news += _changes(state, slug, prs)
        news += _put_back(state, rows)
        news += _stalls(state, led, rows, prs, promoted, now)
    return news


def tick(state, now):
    """Poll once. `state` holds the repo's folder in "cwd" and is updated; returns the lines to wake with."""
    news = _poll(state, now)
    said = {k: t for k, t in state.get("said", {}).items() if 0 <= now - t < REPEAT_GAP}
    lines = []
    for key, text in news:
        if key not in said:
            said[key] = now
            lines.append(text)
    state["said"] = said
    if _sweep_is_due(state["cwd"], now):
        run_sweep(state["cwd"])
    return lines


def session_pid(table, me, hint):
    """The claude process among the ancestors of `me`: the nearest one that is `hint` (CLAUDE_PID)
    or is named claude. A wrapping `sh` may stand between, so the parent alone is not enough.

    `table` is {pid: (parent pid, command)}. Without a match it is the parent."""
    pid, seen = table.get(me, (0, ""))[0], set()
    while pid > 1 and pid in table and pid not in seen:
        seen.add(pid)
        parent, command = table[pid]
        if pid == hint or os.path.basename(command) == "claude":
            return pid
        pid = parent
    return table.get(me, (os.getppid(), ""))[0]


def _claude_pid():
    table = {}
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=10)
        for line in out.stdout.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3:
                table[int(parts[0])] = (int(parts[1]), parts[2])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    hint = os.environ.get("CLAUDE_PID", "")
    return session_pid(table, os.getpid(), int(hint) if hint.isdigit() else None)


def _alive(pid):
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _seconds(name, default):
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _load(path):
    """The stored state, or {} when there is none that can be read."""
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _prune(folder, now):
    """Drop the files of sessions that have not polled for a week."""
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if name.endswith(".json") and now - os.path.getmtime(path) > STATE_MAX_AGE:
                os.remove(path)
                with contextlib.suppress(OSError):
                    os.remove(path[:-len(".json")] + ".lock")


def _enabled():
    cfg = guard_lib.load_config()
    return guard_lib.hook_enabled(cfg, "watchdog") and guard_lib.hook_enabled(cfg, "stop_watch")


def _start():
    """(state path, state) for a new Stop event, or None when there is nothing to watch."""
    data = guard_lib.gate("watchdog")
    if not data or data.get("agent_id") or not _enabled():
        return None
    cwd = os.path.abspath(data.get("cwd") or os.getcwd())
    remotes = subprocess.run(["git", "-C", cwd, "remote"], capture_output=True, text=True, timeout=10)
    if remotes.returncode != 0 or not remotes.stdout.strip():
        return None
    sid = guard_lib.safe_id(data["session_id"])
    folder = os.path.join(guard_lib.state_dir(), "watchdog")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, sid + ".json")
    state = _load(path)
    # The main checkout, so that a removed worktree does not take the watch with it.
    main_cwd = settings.main_checkout(cwd)
    if state.get("cwd") != main_cwd:
        state = {"cwd": main_cwd}
    state.update(session=sid, parent=_claude_pid())
    return path, state


def _watch(path, state, resumed):
    """Poll until there is news (exit 2), the session is over (return), or it is time to recycle."""
    poll = _seconds("ORCHESTRATOR_WATCHDOG_POLL", POLL)
    recycle = _seconds("ORCHESTRATOR_WATCHDOG_RECYCLE", RECYCLE)
    sid, parent, started = state["session"], state["parent"], time.monotonic()
    with orch_state.file_lock(path[:-len(".json")] + ".lock", 1 if resumed else 0) as locked:
        if not locked:
            return
        if not resumed:
            _prune(os.path.dirname(path), time.time())
            # Read again under the lock: the instance before this one may have written since.
            stored = _load(path)
            if stored.get("cwd") == state["cwd"]:
                state = dict(stored, session=sid, parent=parent)
        os.chdir(state["cwd"])  # gh and the ledger work on the folder they are run in
        while _alive(parent) and guard_lib.has_marker(sid) and _enabled():
            # A wake shows all of stderr, so the warnings of the scripts must not get into it.
            with contextlib.redirect_stderr(io.StringIO()):
                lines = tick(state, time.time())
            # Saved before anything is said: news that cannot be remembered would repeat forever.
            orch_state.write_json_atomic(path, state)
            if lines:
                if _alive(parent):
                    sys.stderr.write("\n".join(lines) + "\n")
                    sys.exit(2)
                return
            if time.monotonic() - started >= recycle:
                script = os.path.abspath(__file__)
                if os.path.isfile(script):  # python would exit 2, a wake, for a script an update removed
                    os.execv(sys.executable, [sys.executable, script, "--state", path])
                return
            time.sleep(poll)


def main():
    try:
        if sys.argv[1:2] == ["--state"]:
            path = sys.argv[2]
            _watch(path, _load(path), resumed=True)
        else:
            found = _start()
            if found:
                _watch(*found, resumed=False)
    except Exception as e:  # noqa: BLE001 - exit 0 with one line: a bug must never wake the session
        sys.stderr.write("orchestrator watchdog: %s: %s\n" % (type(e).__name__, " ".join(str(e).split())))


if __name__ == "__main__":
    guard_lib.run_safely(main)
