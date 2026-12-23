#!/usr/bin/env python3
"""Stop hook, run in the background (asyncRewake): watch the user's PRs and wake the idle session for news.

One instance per session. Every poll marks reviewed PRs ready (pr_ready) and looks for
  - a PR that left draft, merged (opens a landing in the ledger) or closed
  - a PR out of draft that was blocked and is ready again
  - a failed check, a merge conflict, or review activity by someone other than the viewer. A PR
    that is new since the last poll of the session counts too when its check failed or it conflicts
  - a PR put back in draft after it was marked ready
  - a PR with the same blocker for 60 minutes, or ready and still a draft because it cannot be
    marked ready; repeats double up to 4 hours. A draft that never had a recorded review is
    reported 3 times for each head, and a PR held by one that waits for the user is not reported
  - `gh`, or a poll itself, failing 10 polls in a row (once per outage)
News goes to stderr with exit 2, which wakes the session; the next Stop starts the watchdog
again. It also says so and exits 2 shortly before the hook's time limit. It exits 0 when claude
is gone, the marker is removed, or the state cannot be saved, so a bug never wakes the session
in a loop.

State is in watchdog/ in the state folder: <session>.json (what was already seen and said),
<session>.lock, and per repo a .lock (one poll at a time) and a .sweep stamp.
Config key to switch it off: "watchdog": false ("stop_watch": false does the same).
Environment: ORCHESTRATOR_WATCHDOG_POLL and ORCHESTRATOR_WATCHDOG_RECYCLE (seconds),
ORCHESTRATOR_WATCHDOG_LIMIT (seconds until it asks for a restart), ORCHESTRATOR_GH (the gh program).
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
HOOK_TIMEOUT = 86400  # the "timeout" of this hook in hooks.json; the harness stops the process then
LIMIT_MARGIN = 600
STALL = 3600
STALL_CAP = 4 * 3600
STUCK = "ready draft"  # the stall of a PR that is ready but that promote() cannot take out of draft
UNREVIEWED_REPORTS = 3  # stall reports of one head of a draft that never had a recorded review
LOOKUP_CAP = 1800
REPEAT_GAP = 3600  # the same news is not said twice within this time
OUTAGE = 10
SWEEP_GAP = 3600
SWEEP_BUDGET = 60
STATE_MAX_AGE = 7 * 24 * 3600
WAKE_CODES = (10, 11, 12, 15)  # merged and closed come from the ledger, see _finished


def repo_path(cwd, suffix):
    return os.path.join(guard_lib.state_dir(), "watchdog", "%s.%s" % (orch_state.project_slug(cwd), suffix))


def run_sweep(cwd, parent):
    """Remove stale agent worktrees. A failure of the sweep is ignored.

    This hook never kills the sweep, and when claude is gone it only stops waiting for it. The
    sweep's own --budget stops it between steps and never cuts a removal short."""
    script = os.path.join(os.path.dirname(HERE), "scripts", "worktree_sweep.py")
    try:
        process = subprocess.Popen([sys.executable, "-I", script, "--stale", "1", "--apply", "--quiet",
                                    "--budget", str(SWEEP_BUDGET)], cwd=cwd, start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return
    end = time.monotonic() + 2 * SWEEP_BUDGET
    while process.poll() is None and time.monotonic() < end and (parent is None or _alive(parent)):
        time.sleep(0.2)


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


def _promotion(row, again=False):
    text = "#%d is ready to merge%s: %s" % (row["number"], " again" if again else "", row["url"])
    text += ". Risk: %s" % " ".join(row["risk"].split()) if row["risk"] else ""
    # The first try is made before the news, so this wake can say it: nothing is said after the last try.
    with contextlib.suppress(*pr_ready.FAILURES):
        if pr_ready.label_is_missing(row):
            text += ('. The label "%s" could not be set. The next %d polls try again. If the repo has no such label, '
                     "create it; after that, set it by hand" % (pr_ready.READY_LABEL, pr_ready.LABEL_TRIES - 1))
    return text


def _lookup(slug, numbers):
    """Each of these PRs read by number, None for one that could not be read."""
    found = {}
    for number in numbers:
        try:
            found[number] = pr_watch.fetch(slug, [number])[number]
        except pr_ready.FAILURES:
            found[number] = None
    return found


def _due_lookups(state, missing, known, now):
    """The missing PRs to read by number now. One that this session never saw in the search, such as
    another author's, is read less and less often while it stays open or cannot be read."""
    old, waits, due = state.get("lookups", {}), {}, []
    for number in sorted(missing):
        if number not in known:
            at, wait = old.get(str(number), (now, POLL))
            if now >= at:
                at, wait = now + wait, min(wait * 2, LOOKUP_CAP)
                due.append(number)
            waits[str(number)] = [at, wait]
        else:
            due.append(number)
    state["lookups"] = waits
    return due


def _finished(led, open_prs, found, now, news):
    """News of tracked PRs that left the open list. The ledger remembers them, so a merge that
    happened while no session ran is still found, and only one session reports it."""
    for number, rec in sorted(led.prs().items()):
        if number in open_prs:
            if rec.get("closed"):
                led.set_pr(number, closed=None)  # reopened
            continue
        pr = found.get(number)
        if rec.get("closed") or pr is None:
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
        # The ledger's `closed` flag stops a repeat, so a PR closed a second time is news again.
        news.append(("%s %s" % (text, now), text))


def _threads(slug, number, before, after):
    """What is new in the review threads: "thread", "reply" or None.

    `after` gets the latest comment id of each thread, for the next poll. `before` has its thread
    count brought up to date when the threads were judged here, so the count alone says nothing."""
    seen = before.get("threads_seen") if before else None
    moved = (not before or seen is None or before.get("threads_retry")
             or (before["reviews"], before["threads"]) != (after["reviews"], after["threads"]))
    after["threads_seen"] = seen
    if not moved:
        return None
    # The read failed before, the counts were reported then, and nothing has moved since.
    spoke = bool(before and before.get("threads_spoke")
                 and (before["reviews"], before["threads"]) == (after["reviews"], after["threads"]))
    if seen is None and not after["all_threads"]:
        after["threads_seen"] = {}
        return None
    try:
        heads = pr_watch.thread_heads(slug, number)
    except pr_ready.FAILURES + (TypeError,):
        after["threads_retry"] = True  # the counts speak for this poll, and the next one looks again
        if spoke:
            after["threads_spoke"] = True
        return None
    after["threads_seen"] = {name: head[0] for name, head in heads.items()}
    if seen is None:
        return None
    before["threads"] = after["threads"]
    if spoke:
        return None
    fresh = [name for name, (comment, mine, resolved) in heads.items()
             if not mine and not resolved and seen.get(name) != comment]
    if not fresh:
        return None
    return "thread" if any(name not in seen for name in fresh) else "reply"


def _changes(state, slug, prs, unread, news):
    """What happened to each PR since the last poll. `unread` PRs keep what was known."""
    is_first = "snapshot" not in state
    old = {int(n): p for n, p in state.get("snapshot", {}).items()}
    new = {n: dict(p) for n, p in prs.items()}  # a copy: refresh needs the live UNKNOWN
    pr_watch.keep_known_mergeable(old, new)
    quiet, threads = {}, {}
    for number, after in new.items():
        before = dict(old[number]) if number in old else None
        if before and before["mergeable"] == "UNKNOWN":
            before["mergeable"] = after["mergeable"]  # the first poll could not see it, so it is not new
        elif not before and not is_first and after["mergeable"] == "UNKNOWN":
            after["mergeable"] = "MERGEABLE"  # a conflict of a new PR is news, also when GitHub is late
        failing = after["checks"] in ("FAILURE", "ERROR")
        conflict = after["mergeable"] == "CONFLICTING"
        # How often it turned bad, so that the next failure of the same head is other news.
        after["failed"] = (before or {}).get("failed", 0) + bool(
            before and failing and before["checks"] not in ("FAILURE", "ERROR"))
        after["conflicted"] = (before or {}).get("conflicted", 0) + bool(
            before and conflict and before["mergeable"] != "CONFLICTING")
        found = _threads(slug, number, before, after)  # before the muting: it needs the old counts
        if found:
            threads[number] = found
        if before:
            for kind in ("comments", "reviews"):
                if after[kind] > before[kind] and after[kind + "_mine"]:
                    before[kind] = after[kind]  # the viewer's own, so no news
            quiet[number] = before
        elif not is_first:
            # New since the last poll: only a failed check or a conflict is news.
            quiet[number] = dict(after, checks="NONE", mergeable="MERGEABLE")
    hits = [(int(reason.split()[0][1:]), code, reason) for code, reason in pr_watch.diff(quiet, new)
            if code in WAKE_CODES]
    spoken = {number for number, code, _ in hits if code == 11}
    for number, _, reason in hits:
        if new[number].get("threads_retry") and reason.endswith(("new review", "new unresolved thread")):
            new[number]["threads_spoke"] = True  # so the retry does not say the same thread again
    hits += [(number, 11, "#%d %s" % (number, "new unresolved thread" if kind == "thread"
                                      else "new reply in an unresolved thread"))
             for number, kind in threads.items() if number not in spoken]
    for number, _, reason in hits:
        pr = new[number]
        text = "%s: %s" % (reason, pr["url"])
        what = [pr[k] for k in ("sha", "comments", "reviews", "threads", "review", "failed", "conflicted",
                                "threads_seen")]
        news.append(("%s %s" % (text, json.dumps(what, sort_keys=True)), text))
    new.update({n: old[n] for n in unread if n in old})
    state["snapshot"] = new


def _put_back(led, rows, now, news):
    """Say once that a PR which someone put back in draft will not be marked ready again."""
    for row in rows:
        number, told = row["number"], led.pr(row["number"]).get("told_draft")
        if told and not row["draft"]:
            led.set_pr(number, told_draft=None)  # out of draft again, so the next time is news
        if row["blocker"] != pr_ready.PUT_BACK or told:
            continue
        led.set_pr(number, told_draft=row["head"])
        text = ("#%d is back in draft after it was marked ready, and it will not be marked ready again "
                "unless its review is recorded again (pr_ready.py reviewed): %s" % (number, row["url"]))
        news.append(("%s %s" % (text, now), text))  # `told_draft` stops a repeat


def _stuck_line(row, failed):
    what = "`gh pr ready` keeps failing" if failed["called"] else "it could not be marked ready"
    text = "#%d is ready but still a draft: %s. %s" % (row["number"], what, row["url"])
    return text + (" (last error: %s)" % failed["error"][:150] if failed["error"] else "")


def _told(entry, row, led, now):
    """How often this head was reported as stalled, or None when its reports have no limit: only a draft
    that never had a recorded review has one. After the last report, a new head starts the clock again."""
    rec = led.pr(row["number"])
    if not row["draft"] or rec.get("reviewed") or rec.get("ever_reviewed"):
        return None
    told = entry.get("told")
    if not told or told["head"] != row["head"]:
        if told and told["count"] >= UNREVIEWED_REPORTS:
            entry.update(wait=STALL, next=now + STALL)
        entry["told"] = told = {"head": row["head"], "count": 0}
    return told


def _held_by_waiting(rows, promoted):
    """The blockers "held by #N" where N waits for the user, or is itself held by such a PR."""
    waiting = {r["number"] for r in rows if r["blocker"] == "ready" and (not r["draft"] or r["number"] in promoted)}
    while True:
        held = {"held by #%d" % n for n in waiting}
        more = {r["number"] for r in rows if r["blocker"] in held} - waiting
        if not more:
            return held
        waiting |= more


def _stalls(state, led, rows, prs, promoted, unread, now, news):
    asked = {"held by question %s" % i["id"] for i in led.open_items() if i["kind"] == "question"}
    old = state.get("stalls", {})
    stalls = {str(n): old[str(n)] for n in unread if str(n) in old}  # not seen is not gone
    waiting, has_unknown = _held_by_waiting(rows, promoted), any(r["unknown"] for r in rows)
    for row in rows:
        number = str(row["number"])
        entry = old.get(number)
        # On the first look an UNKNOWN can hide a ready PR, so the clock starts now and not at an old time.
        is_unsure = not entry and (row["unknown"] if row["blocker"] == "checks running"
                                   else has_unknown and row["blocker"].startswith("held by #"))
        # One pass of UNKNOWN turns a ready row into "checks running": the stuck draft keeps its clock.
        if (entry and entry["blocker"] == STUCK and not entry.get("unknown") and entry["head"] == row["head"]
                and row["blocker"] == "checks running" and prs[row["number"]]["mergeable"] == "UNKNOWN"):
            stalls[number] = dict(entry, unknown=True)
            continue
        failed = None
        if row["blocker"] == "ready":
            # A draft that someone put back has its own line, and any other ready PR waits for the user.
            failed = led.pr(row["number"]).get("promote_failed")
            if (not row["draft"] or row["undone"] or row["number"] in promoted
                    or not failed or failed["head"] != row["head"]):
                continue
            blocker, mark, since = STUCK, ("at", failed["at"]), failed["at"]
        elif row["blocker"] in asked or row["blocker"] == pr_ready.PUT_BACK:
            continue  # the due gate asks the question again; the user chose the draft state
        else:
            blocker, mark, since = row["blocker"], ("since", row["since"]), row["since"]
        if not entry or entry["blocker"] != blocker or entry.get(mark[0]) != mark[1]:
            told = entry.get("told") if entry else None
            entry = {"blocker": blocker, mark[0]: mark[1], "head": row["head"], "wait": STALL,
                     "next": since + STALL, "told": told}
        entry["unknown"] = False
        if blocker in waiting or is_unsure:
            entry.update(wait=STALL, next=now + STALL)  # the user merges that PR; the clock starts after that
        told = _told(entry, row, led, now)
        if now >= entry["next"] and (told is None or told["count"] < UNREVIEWED_REPORTS):
            if told:
                told["count"] += 1
            if failed:
                text = _stuck_line(row, failed)
                news.append(("%s %s" % (text, row["head"]), text))
            else:
                text = "#%s is stalled: %s for %s: %s" % (number, blocker, pr_ready._age(now - since), row["url"])
                news.append((text, text))
                if not row["draft"]:
                    led.set_pr(row["number"], was_blocked=True)  # reported, so the repair is news too
            entry["wait"] = min(entry["wait"] * 2, STALL_CAP)
            entry["next"] = now + entry["wait"]
        stalls[number] = entry
    state["stalls"] = stalls


def _poll(state, now, news):
    """One look at GitHub, under the repo's lock. Adds (key, line) to `news` as each is found, so an
    error keeps what came before it. True when the whole poll ran."""
    cwd = state["cwd"]
    with orch_state.file_lock(repo_path(cwd, "lock"), 0) as locked:
        if not locked:
            return False  # another session is polling; the next poll is soon enough
        try:
            slug = state.get("slug") or pr_watch.repo_slug(None)
            prs = pr_watch.fetch(slug, [])
        except pr_ready.FAILURES as e:
            state["failures"] = state.get("failures", 0) + 1
            if state["failures"] == OUTAGE:
                text = ("gh failed %d times in a row, so pull requests are not watched until it works again: %s"
                        % (OUTAGE, " ".join(str(e).split())))
                news.append(("%s %s" % (text, now), text))
            return False
        state["slug"], state["failures"] = slug, 0
        prs = {n: p for n, p in prs.items() if p["state"] == "OPEN"}
        led = Ledger(cwd)
        records = led.prs()
        # One search answer can lack a PR, so what is missing is read by number before it counts as gone.
        known = {int(n) for n in state.get("snapshot", {})}
        closed = {n for n, rec in records.items() if rec.get("closed")}
        found = _lookup(slug, _due_lookups(state, (known | set(records)) - set(prs) - closed, known, now))
        # Only a PR that the search has shown joins: a record can be of another author's PR.
        prs.update({n: p for n, p in found.items() if n in known and p and p["state"] == "OPEN"})
        unread = {n for n, p in found.items() if n in known and p is None}
        rows = pr_ready.refresh(cwd, slug, now, prs=prs)
        by_number = {r["number"]: r for r in rows}
        promoted = pr_ready.promote(rows, now)
        for number in promoted:
            text = _promotion(by_number[number])
            news.append(("%s %s" % (text, now), text))  # the ledger's `promoted` stops a repeat
        for number in pr_ready.ready_again(rows):
            text = _promotion(by_number[number], again=True)
            news.append(("%s %s" % (text, now), text))  # the ledger's `was_blocked` stops a repeat
        _finished(led, prs, found, now, news)
        _changes(state, slug, prs, unread, news)
        _put_back(led, rows, now, news)
        _stalls(state, led, rows, prs, promoted, unread, now, news)
    return True


def tick(state, now):
    """Poll once. `state` holds the repo's folder in "cwd" and is updated; returns the lines to wake with."""
    news = []
    try:
        whole = _poll(state, now, news)
        if not news and _sweep_is_due(state["cwd"], now):
            run_sweep(state["cwd"], state.get("parent"))
        if whole:
            state["errors"] = 0
    except Exception as e:  # noqa: BLE001 - one bad poll must not end the watch of an idle session
        state["errors"] = state.get("errors", 0) + 1
        if state["errors"] == OUTAGE:
            text = ("the pull request watch hit an error %d polls in a row, so some news may be missing: %s: %s"
                    % (OUTAGE, type(e).__name__, " ".join(str(e).split())))
            news.append(("%s %s" % (text, now), text))
    said = {k: t for k, t in state.get("said", {}).items() if 0 <= now - t < REPEAT_GAP}
    lines = []
    for key, text in news:
        if key not in said:
            said[key] = now
            lines.append(text)
    state["said"] = said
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


def on_github(cwd):
    """True when the `origin` remote is on github.com, as sweep.sh decides it. An ssh host alias counts
    when it contains github.com. GitHub Enterprise is not covered."""
    url = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=10)
    return url.returncode == 0 and "github.com" in url.stdout


def for_repo(state, cwd):
    """The part of a session's state for the repo at cwd. `others` keeps the part of each other repo."""
    if state.get("cwd") == cwd:
        return state
    others = state.pop("others", {})
    if state.get("cwd"):
        others[state["cwd"]] = state
    mine = others.pop(cwd, {"cwd": cwd})
    return dict(mine, others=others) if others else mine


def _start():
    """(state path, state) for a new Stop event, or None when there is nothing to watch."""
    data = guard_lib.gate("watchdog")
    if not data or data.get("agent_id") or not _enabled():
        return None
    cwd = os.path.abspath(data.get("cwd") or os.getcwd())
    if not on_github(cwd):
        return None
    sid = guard_lib.safe_id(data["session_id"])
    folder = os.path.join(guard_lib.state_dir(), "watchdog")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, sid + ".json")
    # The main checkout, so that a removed worktree does not take the watch with it.
    state = for_repo(_load(path), settings.main_checkout(cwd))
    state.update(session=sid, parent=_claude_pid(), started=time.time())
    return path, state


def _watch(path, state, resumed):
    """Poll until there is news (exit 2), the session is over (return), or it is time to recycle."""
    poll = _seconds("ORCHESTRATOR_WATCHDOG_POLL", POLL)
    recycle = _seconds("ORCHESTRATOR_WATCHDOG_RECYCLE", RECYCLE)
    lifetime = _seconds("ORCHESTRATOR_WATCHDOG_LIMIT", HOOK_TIMEOUT - LIMIT_MARGIN)
    sid, parent, started = state["session"], state["parent"], time.monotonic()
    began = state.get("started") or time.time()  # of the process, which keeps its time limit through a recycle
    with orch_state.file_lock(path[:-len(".json")] + ".lock", 1 if resumed else 0) as locked:
        if not locked:
            return
        if not resumed:
            _prune(os.path.dirname(path), time.time())
            # Read again under the lock: the instance before this one may have written since.
            state = dict(for_repo(_load(path), state["cwd"]), session=sid, parent=parent, started=began)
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
            if time.time() - began >= lifetime:
                if _alive(parent):
                    sys.stderr.write("The pull request watch is near its time limit; it starts again "
                                     "after your next stop.\n")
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
