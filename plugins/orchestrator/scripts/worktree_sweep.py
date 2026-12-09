#!/usr/bin/env python3
"""Remove finished git worktrees safely.

Usage: python3 -I worktree_sweep.py [--apply] [--orphans] [--idle DAYS] [--include-locked]
                                    [--no-fetch] [--quiet] [--repo DIR] [--budget SECONDS]
       python3 -I worktree_sweep.py [--apply] --done PATH_OR_AGENT_ID [...] [--no-fetch] [--quiet]

Run it inside any folder of a repo. It needs git and gh. The default is a dry
run: it prints what it would remove and why every other worktree stays.

A worktree is removed only when ALL of these hold:
  - it is not the main worktree and its branch is not the default branch,
  - a PR of its branch covers its HEAD (the PR head commit is HEAD, or HEAD is an
    ancestor of it; the PR head is fetched from `pull/<n>/head` when the commit is
    missing, except with --no-fetch) and that PR is merged or closed (asked from gh).
    No other PR of the same branch name counts. When a PR cannot be checked, it stays,
  - the tree has no uncommitted or untracked files, and no ignored file that is not
    on the junk list (node_modules, .pnpm-store, dist, build, out, coverage, .turbo,
    .moon/cache, .next, .astro, __pycache__, .pytest_cache, *.log, .DS_Store). Change the
    list with the `sweep_ignored_ok` key of config.json in the state folder. A file named
    .env* or a database file (*.db, *.sqlite*) is never junk, so it keeps the tree,
  - the worktree is not locked (a locked tree stays; --include-locked opts in, and even
    then a lock whose reason names a live pid keeps it; when the reason also gives the
    start time of that pid and it differs from the process start time, the pid was
    reused and counts as dead),
  - no commit of the branch is missing from the remote (or from the PR),
  - no process has its working directory inside the tree. When that check
    cannot run, the worktree stays.
With --idle DAYS, a clean and fully pushed worktree that nobody touched for
DAYS days is removed too (its branch stays).

GitHub is asked once per run: one `gh pr list --state all --limit 300`, matched here by
head branch, the repo owner and the head commit as above. Every gh and lsof call has a 20 s limit;
when one runs out, every worktree stays. --budget SECONDS stops the whole run after that
long (exit 5, nothing removed after that point).

The main worktree is never touched. `git worktree remove` runs without --force and
HEAD is never detached first; when git refuses, the tree stays as it was (a lock
this run took off is put back) and the KEEP line says so.
After a removal for a merged or closed PR (or with --done), the local branch is
deleted only when it still points at the removed tree's HEAD and that commit is
contained in a remote-tracking ref or in the default branch, or is exactly the head
commit of a merged PR; else the branch stays (a closed, unmerged PR head keeps it). A tree removed by --idle keeps its branch.

Folders under .claude/worktrees that git no longer lists are reported as
orphans, with their file count and size. A folder that contains or is inside a
registered worktree is never an orphan (its other children are judged instead).
A symlink is never followed, removed or counted as removed. An orphan is
removed only with --apply --orphans, only when no process is inside it, and
only when no file or folder in it (the folder itself too) was modified in the last 24 hours.

--done PATH_OR_AGENT_ID [...] is the mode for the orchestrator after a worker report.
It looks only at the named worktrees (a path, a folder name `<id>` or `agent-<id>`, or
an id in the lock reason; each must match exactly one linked worktree; a tree named twice
counts once). A named worktree is removed, and unlocked first if it is locked, only when
ALL of these hold: it is not the main worktree or on the default branch, it is clean
under the same ignored-file rules, its HEAD is contained in a remote-tracking ref (after
the fetch, unless --no-fetch) or is exactly the head commit of a merged PR, or of a
closed PR while the tree is on its branch, which then stays (gh is asked only in that
case, once), and no process has its working directory inside.
Claude Code locks an agent worktree with the pid of the session (reason `claude agent
<name> (pid <n> start <ctime in UTC>)`), so that lock outlives the agent; --done ignores
a lock whose reason starts with `claude agent` and keeps a tree with any other lock.
It does not check that the agent has stopped: use --done only for an agent whose
completion notice has arrived.
--done does not go with --idle, --orphans or --include-locked.

Exit codes: 0 done (also for a dry run), 1 not inside a git repo, 2 bad usage,
5 the --budget ran out, 6 --done kept at least one named worktree.
"""

import argparse
import calendar
import datetime
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orch_state  # noqa: E402

DONE_STATES = ("MERGED", "CLOSED")
NET_TIMEOUT = 20  # seconds for every gh and lsof call
PR_LIMIT = 300
JUNK_DEFAULT = ["node_modules", ".pnpm-store", "dist", "build", "out", "coverage", ".turbo",
                ".moon/cache", ".next", ".astro", "__pycache__", ".pytest_cache", "*.log", ".DS_Store"]
NEVER_JUNK = [".env*", "*.db", "*.sqlite*"]
AGENT_LOCK = "claude agent"  # Claude Code's lock reason for an agent worktree starts so
START_TOLERANCE = 60  # seconds between a lock's recorded start time and the process start
ORPHAN_FRESH = 86400  # an orphan with a file modified this recently stays


class BudgetExceeded(Exception):
    pass


_deadline = None  # time.monotonic() value after which no command starts


def run(args, cwd=None, timeout=120, env=None):
    """Run a command. Return (exit code, stdout). A missing program or a timeout is code 127."""
    if _deadline is not None and _deadline - time.monotonic() <= 0:
        raise BudgetExceeded
    if _deadline is not None:
        timeout = min(timeout, _deadline - time.monotonic())
    try:
        p = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        if _deadline is not None and _deadline - time.monotonic() <= 0:
            raise BudgetExceeded
        return 127, ""
    except OSError:
        return 127, ""
    return p.returncode, p.stdout


def git(cwd, *args):
    return run(["git", "-C", cwd, *args])


def real(path):
    return os.path.realpath(path)


C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def c_unquote(text):
    """The text git wrote with quote_c_style ("..." with backslash escapes and octal bytes),
    as it was before quoting. Text without the quotes is returned as it is."""
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        return text
    body, out, i = text[1:-1], bytearray(), 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if re.fullmatch(r"[0-7]{3}", body[i + 1:i + 4]):
                out.append(int(body[i + 1:i + 4], 8))
                i += 4
                continue
            if nxt in C_ESCAPES:
                out.append(C_ESCAPES[nxt])
                i += 2
                continue
        out += c.encode()
        i += 1
    return out.decode("utf-8", "replace")


def list_worktrees(cwd):
    """Parse `git worktree list --porcelain` into dicts. The first is the main one."""
    code, out = git(cwd, "worktree", "list", "--porcelain")
    if code != 0:
        return None
    trees = []
    for block in out.strip().split("\n\n"):
        wt = {"path": None, "branch": None, "head": None, "locked": False, "bare": False}
        for line in block.splitlines():
            key, _, val = line.partition(" ")
            if key == "worktree":
                wt["path"] = val
            elif key == "HEAD":
                wt["head"] = val
            elif key == "branch":
                wt["branch"] = val.removeprefix("refs/heads/")
            elif key == "locked":
                wt["locked"] = c_unquote(val) or True
            elif key == "bare":
                wt["bare"] = True
        if wt["path"]:
            trees.append(wt)
    return trees


def busy_dirs():
    """Working directories of all processes, or None when lsof cannot say."""
    code, out = run(["lsof", "-a", "-d", "cwd", "-Fn"], timeout=NET_TIMEOUT)
    if code not in (0, 1) or (code == 1 and not out):
        return None
    return [real(line[1:]) for line in out.splitlines() if line.startswith("n")]


def is_busy(path, cwds):
    """True or False, or None when the check could not run."""
    if cwds is None:
        return None
    root = real(path)
    return any(c == root or c.startswith(root + os.sep) for c in cwds)


def repo_owner(main):
    """Login of the owner of the base repo, or None when gh cannot say."""
    code, out = run(["gh", "repo", "view", "--json", "owner", "--jq", ".owner.login"], cwd=main, timeout=NET_TIMEOUT)
    return out.strip().lower() if code == 0 and out.strip() else None


def load_prs(main):
    """All PRs of the repo from one gh call, newest first, as a list. False on error or timeout."""
    code, out = run(["gh", "pr", "list", "--state", "all", "--limit", str(PR_LIMIT), "--json",
                     "number,state,headRefName,headRefOid,headRepositoryOwner"], cwd=main, timeout=NET_TIMEOUT)
    if code != 0:
        return False
    try:
        prs = json.loads(out)
    except ValueError:
        return False
    return prs if isinstance(prs, list) else False


def has_commit(cwd, oid):
    return git(cwd, "cat-file", "-e", f"{oid}^{{commit}}")[0] == 0


def pr_applies(cwd, pr, head, can_fetch):
    """True when the PR covers the local HEAD: its head commit is HEAD, or HEAD is an
    ancestor of it. False when it does not. None when it cannot be checked."""
    oid = pr.get("headRefOid")
    if not oid or not head:
        return None
    if oid == head:
        return True
    if not has_commit(cwd, oid):
        if not can_fetch:
            return None
        git(cwd, "fetch", "--quiet", "origin", f"pull/{pr.get('number')}/head")
        if not has_commit(cwd, oid):
            return None
    code, _ = git(cwd, "merge-base", "--is-ancestor", head, oid)
    return {0: True, 1: False}.get(code)


def pr_info(prs, owner, branch, head, cwd=None, can_fetch=False):
    """The PR that covers the local HEAD of a branch. Return (pr, note): pr is a dict, None
    when no PR covers HEAD, or False when unknown; note says why when pr is not a dict.

    Only a PR whose head repo has the base repo's owner counts (a fork's branch of the same
    name is another branch). A PR covers HEAD only when its head commit is HEAD or HEAD is
    an ancestor of it (fetching `pull/<n>/head` when the commit is missing and fetches are
    allowed). There is no fallback to another PR of the same name: a follow-up commit after
    a merge, or a branch name reused from the default branch, is not covered. When any PR
    of the branch cannot be checked, the state is unknown. A full list that shows no PR is
    not proof, so that case is unknown too."""
    unknown = "PR state unknown (gh failed, timed out, or too many PRs)"
    if prs is False or owner is None:
        return False, unknown
    mine = [p for p in prs if p.get("headRefName") == branch
            and str((p.get("headRepositoryOwner") or {}).get("login", "")).lower() == owner]
    covering = []
    for p in mine:
        applies = pr_applies(cwd, p, head, can_fetch) if cwd else (p.get("headRefOid") == head or None)
        if applies is None:
            return False, f"PR state unknown (cannot check whether PR #{p.get('number')} contains HEAD)"
        if applies:
            covering.append(p)
    if covering:
        live = [p for p in covering if p.get("state") not in DONE_STATES]
        exact = [p for p in covering if p.get("headRefOid") == head]
        return max(live or exact or covering, key=lambda p: p["number"]), None
    if len(prs) >= PR_LIMIT:
        return False, unknown
    if mine:
        return None, "no PR for the local HEAD (the PRs of the branch do not contain it)"
    return None, "no PR for the branch"


def done_pr_heads(prs):
    """{head commit: state} of merged or closed PRs (MERGED wins when both share a commit).
    A merged head lets the local branch go; a closed one only lets the tree go while the
    local branch, which holds the commits, stays."""
    heads = {}
    for p in prs if isinstance(prs, list) else []:
        if p.get("state") in DONE_STATES and p.get("headRefOid") and heads.get(p["headRefOid"]) != "MERGED":
            heads[p["headRefOid"]] = p["state"]
    return heads


def default_branch(main):
    code, out = git(main, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if code == 0 and out.strip():
        return out.strip().removeprefix("origin/")
    for b in ("main", "master"):
        if git(main, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{b}")[0] == 0:
            return b
    return "main"


def pushed(path, head, pr):
    """True when no commit is missing from a remote ref or from the PR head."""
    if pr and pr.get("headRefOid") == head:
        return True
    return on_remote_ref(path, head)


def last_touched(path, head):
    """Newest sign of work: commit time, and the mtime of HEAD and the index."""
    times = []
    code, out = git(path, "log", "-1", "--format=%ct", head)
    if code == 0 and out.strip().isdigit():
        times.append(int(out.strip()))
    code, gd = git(path, "rev-parse", "--absolute-git-dir")
    if code == 0:
        for name in ("HEAD", "index"):
            try:
                times.append(os.stat(os.path.join(gd.strip(), name)).st_mtime)
            except OSError:
                pass
    return max(times) if times else None


def parse_start(text):
    """A start time written in a lock reason as epoch seconds, or None when it cannot be read.

    Takes epoch seconds or milliseconds (from 2001 to tomorrow), ISO 8601 (UTC when it
    names no offset), or the ctime form (`Mon Dec  8 10:00:00 2026`) read as UTC: Claude Code
    writes the lock start time in UTC, and process_start runs ps with TZ=UTC."""
    text = " ".join(text.split())
    if re.fullmatch(r"\d+(\.\d+)?", text):
        # Only a plausible epoch in seconds or milliseconds; any other number is unreadable,
        # so the pid counts as alive.
        value, latest = float(text), time.time() + 86400
        if 1e9 <= value <= latest:
            return value
        if 1e12 <= value <= latest * 1000:
            return value / 1000
        return None
    try:
        stamp = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=datetime.timezone.utc)
        return stamp.timestamp()
    except ValueError:
        pass
    try:
        return calendar.timegm(time.strptime(text, "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def process_start(pid):
    """Start time of a process as epoch seconds, or None when ps cannot say. ps prints it
    in UTC (TZ=UTC), the same zone as the lock reason."""
    code, out = run(["ps", "-o", "lstart=", "-p", str(pid)], timeout=NET_TIMEOUT,
                    env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    if code != 0 or not out.strip():
        return None
    return parse_start(out)


def lock_pid_alive(reason):
    """True when the lock reason names a pid that is alive and was not reused.

    A reason such as `claude agent <id> (pid N start T)` carries the start time of that
    process. When both that time and the live process start time can be read and they
    differ by more than START_TOLERANCE, the pid now belongs to another process: dead."""
    reason = reason if isinstance(reason, str) else ""
    m = re.search(r"pid[^0-9]*(\d+)", reason, re.IGNORECASE)
    if not m:
        return False
    pid = int(m.group(1))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # exists, owned by someone else
    sm = re.search(r"\bstart[\s:=]+([^)]*?)\s*(?:\)|$)", reason[m.end():], re.IGNORECASE)
    claimed = parse_start(sm.group(1)) if sm else None
    if claimed is not None:
        actual = process_start(pid)
        if actual is not None and abs(actual - claimed) > START_TOLERANCE:
            return False
    return True


def ignored_ok_list():
    """Junk allow-list: the `sweep_ignored_ok` config key, else the default."""
    value = orch_state.load_config().get("sweep_ignored_ok")
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    return JUNK_DEFAULT


def is_junk(path, allow):
    """True when an ignored path is on the allow-list. .env* and database files never are."""
    path = path.strip().strip('"').rstrip("/")
    base = path.rsplit("/", 1)[-1]
    if any(fnmatch.fnmatch(base, pat) for pat in NEVER_JUNK):
        return False
    for pat in allow:
        pat = pat.strip("/")
        if "/" in pat:
            if path == pat or path.endswith("/" + pat):
                return True
        elif fnmatch.fnmatch(base, pat):
            return True
    return False


def tree_state(path):
    """(count of uncommitted or untracked paths, list of ignored paths) or None when git failed."""
    code, out = git(path, "--no-optional-locks", "status", "--porcelain", "--ignored=matching")
    if code != 0:
        return None
    dirty, ignored = 0, []
    for ln in out.splitlines():
        if ln.startswith("!! "):
            ignored.append(ln[3:])
        elif ln.strip():
            dirty += 1
    return dirty, ignored


def why_not_clean(path, cwds, allow):
    """None when the folder exists, no process is inside, and it holds nothing that a
    removal would lose (under the ignored-file rules). Else the reason it stays."""
    if not os.path.isdir(path):
        return "folder is missing (git worktree prune clears it)"
    busy = is_busy(path, cwds)
    if busy is None:
        return "cannot tell whether a process is inside (lsof failed)"
    if busy:
        return "a process has its working directory inside"
    st = tree_state(path)
    if st is None:
        return "git status failed"
    dirty, ignored = st
    if dirty:
        return f"{dirty} uncommitted or untracked file(s)"
    keepers = [p for p in ignored if not is_junk(p, allow)]
    if keepers:
        shown = ", ".join(p.strip().strip('"') for p in keepers[:3]) + (" ..." if len(keepers) > 3 else "")
        return f"{len(keepers)} ignored path(s) not on the junk list: {shown}"
    return None


def on_remote_ref(cwd, head):
    """True when some remote-tracking ref contains the commit."""
    code, out = git(cwd, "branch", "-r", "--contains", head)
    return code == 0 and any(l.strip() and "->" not in l for l in out.splitlines())


def judge(main, wt, cwds, idle_days, now, prs=False, owner=None, allow=None, include_locked=False,
          default=None, can_fetch=False):
    """Return (remove, reason, delete_branch)."""
    path, branch, head = wt["path"], wt["branch"], wt["head"]
    allow = JUNK_DEFAULT if allow is None else allow
    if branch and branch == default:
        return False, "on the default branch (never judged)", False
    if wt["locked"]:
        reason = wt["locked"] if isinstance(wt["locked"], str) else ""
        if not include_locked:
            return False, f"locked{': ' + reason if reason else ''} (kept; --include-locked opts in)", False
        if lock_pid_alive(reason):
            return False, f"locked by a live process ({reason})", False
    problem = why_not_clean(path, cwds, allow)
    if problem:
        return False, problem, False

    pr, note = pr_info(prs, owner, branch, head, cwd=path, can_fetch=can_fetch) if branch else (None, None)
    if branch is None:
        pr_note = "detached HEAD"
    elif not isinstance(pr, dict):
        pr_note = note
    elif pr["state"] not in DONE_STATES:
        pr_note = f"PR #{pr['number']} is {pr['state'].lower()}"
    else:
        pr_note = None

    is_pushed = pushed(path, head, pr if isinstance(pr, dict) else None)
    if pr_note is None:
        if not is_pushed:
            return False, f"commits missing from the remote (PR #{pr['number']} {pr['state'].lower()})", False
        return True, f"PR #{pr['number']} {pr['state'].lower()}, clean, pushed", True
    if idle_days is not None and is_pushed:
        touched = last_touched(path, head)
        if touched is not None and now - touched >= idle_days * 86400:
            return True, f"idle {int((now - touched) // 86400)} days, clean, pushed (branch kept)", False
    if not is_pushed and not pr_note.startswith("PR #"):
        return False, f"{pr_note}; also has commits missing from the remote", False
    return False, pr_note, False


def find_named(trees, name):
    """The one linked worktree that NAME means: a path, a folder name (`<id>` or
    `agent-<id>`), or an agent id in the lock reason. Return (tree, None) or (None, reason)."""
    main_real = real(trees[0]["path"])
    target = real(name) if os.path.exists(name) else None
    if target == main_real:
        return None, "the main worktree is never removed"
    matches = []
    for wt in trees[1:]:
        p = real(wt["path"])
        reason = wt["locked"] if isinstance(wt["locked"], str) else ""
        agent = re.search(r"\bagent\s+([^\s()]+)", reason)
        if p == target or os.path.basename(p) in (name, f"agent-{name}") or (agent and agent.group(1) == name):
            matches.append(wt)
    if not matches:
        return None, "no linked worktree matches"
    if len(matches) > 1:
        return None, f"matches {len(matches)} worktrees (name one path)"
    return matches[0], None


def judge_done(wt, cwds, allow, default, pr_heads):
    """--done rules: clean, HEAD on a remote-tracking ref or the head commit of a merged or
    closed PR, no process inside, and no lock other than Claude Code's agent lock.
    `pr_heads` is called only when HEAD is on no remote-tracking ref; it returns the set
    of merged or closed PR head commits, or None when gh failed. Return (remove, reason)."""
    if wt["bare"]:
        return False, "bare repository"
    if wt["branch"] and wt["branch"] == default:
        return False, "on the default branch (never removed)"
    if wt["locked"] and not (isinstance(wt["locked"], str) and wt["locked"].startswith(AGENT_LOCK)):
        shown = f" ({wt['locked']})" if isinstance(wt["locked"], str) else ""
        return False, f"locked by something other than a Claude Code agent{shown}; unlock it by hand"
    problem = why_not_clean(wt["path"], cwds, allow)
    if problem:
        return False, problem
    if not wt["head"]:
        return False, "no HEAD commit"
    if on_remote_ref(wt["path"], wt["head"]):
        return True, "named with --done, clean, HEAD on a remote-tracking ref"
    heads = pr_heads()
    if heads is None:
        return False, "HEAD is not on any remote-tracking ref and gh failed (cannot check the PRs)"
    state = heads.get(wt["head"])
    if state == "MERGED":
        return True, "named with --done, clean, HEAD is the head commit of a merged PR"
    if state == "CLOSED" and wt["branch"]:
        return True, "named with --done, clean, HEAD is the head commit of a closed PR (its branch stays)"
    return False, "HEAD is not on any remote-tracking ref or the head of a merged or closed PR (push it first)"


def run_done(args, trees, main_path, default, cwds, allow):
    """Handle --done: only the named worktrees. Exit 0 when all went (or would go), else 6."""
    lines, removed, removable, kept, seen = [], 0, 0, 0, set()
    cache = {}

    def pr_heads():
        # Asked from gh once, and only when a named tree's HEAD is on no remote-tracking ref.
        # None when gh failed.
        if "heads" not in cache:
            prs = load_prs(main_path)
            cache["heads"] = None if prs is False else done_pr_heads(prs)
        return cache["heads"]

    for name in args.done:
        wt, why = find_named(trees, name)
        if wt is None:
            kept += 1
            lines.append(f"KEEP    {name}: {why}")
            continue
        if real(wt["path"]) in seen:
            continue  # the same tree named twice
        seen.add(real(wt["path"]))
        label = wt["branch"] or "(detached)"
        ok, reason = judge_done(wt, cwds, allow, default, pr_heads)
        if not ok:
            kept += 1
            lines.append(f"KEEP    {wt['path']} [{label}]: {reason}")
        elif not args.apply:
            removable += 1
            lines.append(f"REMOVE  {wt['path']} [{label}]: {reason}")
        else:
            err, note = remove(main_path, wt, True, default, cache.get("heads"))
            if err:
                kept += 1
                lines.append(f"KEEP    {wt['path']} [{label}]: {err}")
            else:
                removed += 1
                lines.append(f"REMOVED {wt['path']} [{label}]: {reason}{note}")
    if args.apply:
        git(main_path, "worktree", "prune")
    if not args.quiet:
        for line in lines:
            print(line)
    verb = "removed" if args.apply else "removable (dry run)"
    print(f"worktree sweep --done: {removed if args.apply else removable} {verb}, {kept} kept")
    return 6 if kept else 0


def branch_safe_to_delete(main, branch, head, default, pr_heads=None):
    """True when deleting the local branch loses no commit: it still points at HEAD of the
    removed tree, and that commit is contained in a remote-tracking ref or the default
    branch, or is exactly the head commit of a merged PR (`pr_heads`, from done_pr_heads).
    A closed, unmerged PR head is not enough: the local branch keeps those commits."""
    code, out = git(main, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if code != 0 or out.strip() != head:
        return False
    if (pr_heads or {}).get(head) == "MERGED" or on_remote_ref(main, head):
        return True
    return git(main, "merge-base", "--is-ancestor", head, f"refs/heads/{default}")[0] == 0


def remove(main, wt, delete_branch, default, pr_heads=None):
    """Unlock if needed, run `git worktree remove` (no --force), then delete the branch when
    allowed and safe. HEAD is never touched first. When git refuses, the tree stays exactly
    as it was: a lock this run took off is put back with its reason.

    Return (error text or None, note about the branch)."""
    path, branch, head = wt["path"], wt["branch"], wt["head"]
    unlocked = False
    if wt["locked"]:
        if git(main, "worktree", "unlock", path)[0] != 0:
            return "git worktree unlock refused (kept)", ""
        unlocked = True
    code, _ = git(main, "worktree", "remove", path)
    if code != 0:
        if unlocked:
            reason = wt["locked"] if isinstance(wt["locked"], str) else None
            git(main, "worktree", "lock", *(["--reason", reason] if reason else []), path)
        return "git worktree remove refused (kept as it was)", ""
    if not branch:
        return None, ""
    if not delete_branch:
        return None, "; branch kept"
    if not branch_safe_to_delete(main, branch, head, default, pr_heads):
        return None, "; branch kept (its head is on no remote-tracking ref, the default branch or a merged PR head)"
    # Checked just above: every commit of the branch is on a remote ref, the default branch or a merged PR head.
    if git(main, "branch", "-D", branch)[0] != 0:
        return None, "; branch kept (git branch -D refused)"
    return None, "; branch deleted"


def _inside(path, root):
    return path == root or path.startswith(root + os.sep)


def orphans(main, listed):
    """Folders under .claude/worktrees that git does not list, as (path, note) pairs.

    A folder that contains a registered worktree deeper down is not an orphan: its
    children are judged instead. A folder inside a registered worktree is not one either.
    A symlink is never an orphan and is never followed (note "symlink")."""
    base = os.path.join(real(main), ".claude", "worktrees")
    if not os.path.isdir(base):
        return []
    if real(base) != base:  # .claude or .claude/worktrees is a symlink: paths would not compare
        return [(base, "symlink")]
    main_real = real(main)
    known = [real(w["path"]) for w in listed if real(w["path"]) != main_real]
    found = []

    def scan(folder):
        for name in sorted(os.listdir(folder)):
            full = os.path.join(folder, name)
            if os.path.islink(full):
                if os.path.isdir(full):
                    found.append((full, "symlink"))
                continue
            if not os.path.isdir(full):
                continue
            if any(_inside(full, k) for k in known):
                continue
            if any(_inside(k, full) for k in known):
                scan(full)
                continue
            found.append((full, None))

    scan(base)
    return found


def folder_facts(path):
    """(file count, total bytes, newest mtime or None). The mtime is the newest of every file,
    link and folder (the root too): a deleted or renamed file leaves its mark only on its
    folder. Symlinks count as files, never followed."""
    count, size, newest = 0, 0, None
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        if _deadline is not None and _deadline - time.monotonic() <= 0:
            raise BudgetExceeded
        try:
            mtime = os.lstat(dirpath).st_mtime
            newest = mtime if newest is None else max(newest, mtime)
        except OSError:
            pass
        links = [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]
        for name in filenames + links:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            count += 1
            size += st.st_size
            newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
    return count, size, newest


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def main_cli(argv=None):
    """Run the sweep. Exit code 5 when --budget ran out."""
    global _deadline
    _deadline = None
    try:
        return _main_cli(argv)
    except BudgetExceeded:
        print("worktree_sweep: timeout (budget ran out)", file=sys.stderr)
        return 5
    finally:
        _deadline = None


def _main_cli(argv=None):
    global _deadline
    ap = argparse.ArgumentParser(description="Remove finished git worktrees safely.")
    ap.add_argument("--apply", action="store_true", help="remove (default is a dry run)")
    ap.add_argument("--orphans", action="store_true", help="with --apply: delete orphan folders")
    ap.add_argument("--idle", type=float, metavar="DAYS", help="also remove clean, pushed worktrees untouched for DAYS")
    ap.add_argument("--include-locked", action="store_true",
                    help="also consider locked worktrees (one whose lock names a live pid still stays)")
    ap.add_argument("--budget", type=float, metavar="SECONDS", help="stop after SECONDS with exit 5")
    ap.add_argument("--no-fetch", action="store_true", help="do not run git fetch first")
    ap.add_argument("--quiet", action="store_true", help="print only the summary line")
    ap.add_argument("--repo", default=".", help="folder inside the repo (default: current)")
    ap.add_argument("--done", nargs="+", metavar="PATH_OR_AGENT_ID",
                    help="remove exactly these worktrees (locked or not) when clean, pushed and idle; only for agents whose completion notice arrived")
    args = ap.parse_args(argv)
    if args.orphans and not args.apply:
        ap.error("--orphans needs --apply")
    if args.done and (args.idle is not None or args.orphans or args.include_locked):
        ap.error("--done does not go with --idle, --orphans or --include-locked")
    if args.budget:
        _deadline = time.monotonic() + args.budget

    trees = list_worktrees(args.repo)
    if not trees:
        print("worktree_sweep: not inside a git repo", file=sys.stderr)
        return 1
    main_path = trees[0]["path"]
    if not args.no_fetch:
        git(main_path, "fetch", "--quiet", "--prune", "origin")
    default = default_branch(main_path)
    cwds = busy_dirs()
    now = time.time()
    if args.done:
        return run_done(args, trees, main_path, default, cwds, ignored_ok_list())
    todo = [wt for wt in trees[1:] if not wt["bare"]]
    prs = load_prs(main_path) if todo else []
    pr_heads = done_pr_heads(prs)
    owner = repo_owner(main_path) if todo else None
    allow = ignored_ok_list()

    lines, removable, kept, removed, errors = [], 0, 0, 0, 0
    for wt in todo:
        ok, reason, del_branch = judge(main_path, wt, cwds, args.idle, now, prs=prs, owner=owner,
                                       allow=allow, include_locked=args.include_locked,
                                       default=default, can_fetch=not args.no_fetch)
        name = wt["branch"] or "(detached)"
        if ok:
            removable += 1
            if args.apply:
                err, note = remove(main_path, wt, del_branch, default, pr_heads)
                if err:
                    errors += 1
                    lines.append(f"KEEP    {wt['path']} [{name}]: {err}")
                else:
                    removed += 1
                    lines.append(f"REMOVED {wt['path']} [{name}]: {reason}{note}")
            else:
                lines.append(f"REMOVE  {wt['path']} [{name}]: {reason}")
        else:
            kept += 1
            lines.append(f"KEEP    {wt['path']} [{name}]: {reason}")

    # List again: this run may have removed trees, and another session may have added one.
    fresh = list_worktrees(main_path)
    orph = orphans(main_path, fresh) if fresh else []
    orphans_removed = 0
    orph_count = sum(1 for _, note in orph if note != "symlink")
    for path, note in orph:
        if note == "symlink":
            lines.append(f"ORPHAN  {path}: symlink, never followed or removed")
            continue
        if args.quiet and not (args.apply and args.orphans):
            continue  # the line is not printed: skip the walk, it can be slow
        count, size, newest = folder_facts(path)
        held = f"{count} file(s), {human_size(size)}"
        if is_busy(path, cwds) is not False:
            lines.append(f"ORPHAN  {path} ({held}): kept (a process is inside, or the check could not run)")
        elif newest is not None and now - newest < ORPHAN_FRESH:
            lines.append(f"ORPHAN  {path} ({held}): kept (a file or folder was modified in the last 24 hours)")
        elif args.apply and args.orphans:
            shutil.rmtree(path, ignore_errors=True)
            if os.path.lexists(path):
                lines.append(f"ORPHAN  {path} ({held}): removal failed (kept in part)")
            else:
                orphans_removed += 1
                lines.append(f"ORPHAN  {path} ({held}): removed")
        else:
            lines.append(f"ORPHAN  {path} ({held}): not listed by git (remove with --apply --orphans)")

    if args.apply:
        git(main_path, "worktree", "prune")

    if args.apply:
        summary = (f"worktree sweep: removed {removed}, kept {kept + errors}, "
                   f"orphan folders {orph_count} ({orphans_removed} removed)")
    else:
        summary = (f"worktree sweep (dry run): {removable} removable, {kept} kept, "
                   f"{orph_count} orphan folder(s). Run worktree_sweep.py --apply to remove")
    if not args.quiet:
        for line in lines:
            print(line)
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
