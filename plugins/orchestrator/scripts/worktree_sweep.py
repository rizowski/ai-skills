#!/usr/bin/env python3
"""Remove finished git worktrees safely.

Usage: python3 -I worktree_sweep.py [--apply] [--orphans] [--idle DAYS] [--include-locked]
                                    [--no-fetch] [--quiet] [--repo DIR] [--budget SECONDS]
       python3 -I worktree_sweep.py [--apply] --done PATH_OR_AGENT_ID [...] [--no-fetch] [--quiet]
       python3 -I worktree_sweep.py [--apply] --stale DAYS [--no-fetch] [--quiet] [--repo DIR] [--budget SECONDS]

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
long (exit 5). It is checked before each step; a `git worktree remove` that has started, with
the unlock before it, is never cut short, in any mode.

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

--stale DAYS removes agent worktrees that nobody worked in for DAYS days, and first keeps
unsaved work on a local branch. It asks gh nothing, never deletes a branch, never touches
orphan folders or runs `git worktree prune`, and takes the oldest tree first. It looks only at
linked worktrees of this repo whose folder is named `agent-*` and lies under a
`.claude/worktrees` folder, at any depth (not one inside another checkout there). It does not
go with --done, --idle, --orphans or --include-locked. A tree is removed only when no process
is inside, it has no lock other than one that starts with `claude agent` (a live pid in it does
not count: it names the session, which outlives the agent), and nobody worked in it for DAYS.
The signs of work are the commit time of HEAD, the newest entry of the tree's HEAD reflog, the
creation of the worktree, the mtime of each changed or untracked file and of the folder of a
deleted one. The mtimes of the index and of HEAD do not count: any `git status` moves them.
When neither the commit time nor the reflog time can be read, or the creation time or an
existing reflog cannot be read, the tree stays.
  - When files are uncommitted, a commit with HEAD as parent goes on `rescue/<folder>` (then
    `-2` to `-9`; an existing branch is never moved). When the tree is clean but HEAD is on no
    branch and no remote ref, that branch points at HEAD. Nothing is pushed.
  - An ignored file goes when it is junk, is in .worker-pids, or equals the main checkout's
    copy. Any other ignored file keeps the tree. Ignored files never go into a rescue commit.
    A junk folder (dist, build, node_modules and so on) goes with everything inside it.
  - An untracked .env* or database file, or a file in a folder with such a name, is left out
    of the rescue when it equals the main copy; a different one, or an edited tracked one,
    keeps the tree.
  - A submodule folder that is not empty keeps the tree, initialized or not, and so does a
    changed, added or deleted submodule entry.
  - The tree stays during a rebase, merge, cherry-pick, revert or bisect, with a nested git
    repo or submodule, with assume-unchanged or skip-worktree files, with staged content that
    neither HEAD nor the file has, or with unmerged files.
  - Directly before the removal all of this is checked again; any change keeps the tree.
The walk that looks for a nested repo is slow, so only a tree that would otherwise go gets it.
When --apply runs out of --budget, the place is kept in `stale-sweep/` in the state folder and
the next run with a budget continues after the last tree it finished (after the unfinished one
when it finished none, so one large tree cannot block the rest), wrapping at the end.

Exit codes: 0 done (also for a dry run), 1 not inside a git repo, 2 bad usage,
5 the --budget ran out, 6 --done kept at least one named worktree.
"""

import argparse
import calendar
import datetime
import filecmp
import fnmatch
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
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
WORKER_PIDS = ".worker-pids"  # worker_limits' bookkeeping in a tree: never worth keeping
RESCUE_IDENTITY = {"GIT_AUTHOR_NAME": "orchestrator rescue", "GIT_AUTHOR_EMAIL": "rescue@localhost",
                   "GIT_COMMITTER_NAME": "orchestrator rescue", "GIT_COMMITTER_EMAIL": "rescue@localhost"}
# Variables that would point a git command at another repo or index than its -C folder.
GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE")
OPERATIONS = (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"),
              ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"), ("sequencer", "cherry-pick or revert"),
              ("BISECT_LOG", "bisect"))
UNMERGED = ("DD", "AU", "UD", "UA", "DU", "AA", "UU")


class BudgetExceeded(Exception):
    pass


_deadline = None  # time.monotonic() value after which no command starts
_env = None  # the environment of every command in --stale mode


def check_budget():
    if _deadline is not None and _deadline - time.monotonic() <= 0:
        raise BudgetExceeded


def run(args, cwd=None, timeout=120, env=None, unbounded=False, feed=None, errors=None):
    """Run a command. Return (exit code, stdout). A missing program or a timeout is code 127.

    `unbounded` is for a removal and the lock changes around it: no deadline and no timeout
    may stop those halfway. Output is decoded without newline translation, so that a file
    name with a carriage return stays what it is. `feed` is written to stdin; `errors`, a
    list, receives stderr."""
    if unbounded:
        timeout = None
    elif _deadline is not None:
        check_budget()
        timeout = min(timeout, _deadline - time.monotonic())
    try:
        p = subprocess.run(args, cwd=cwd, capture_output=True, timeout=timeout, env=env or _env, input=feed)
    except subprocess.TimeoutExpired:
        check_budget()
        return 127, ""
    except OSError:
        return 127, ""
    if errors is not None:
        errors.append(p.stderr.decode("utf-8", "replace"))
    return p.returncode, p.stdout.decode("utf-8", "surrogateescape")


def git(cwd, *args, **kw):
    return run(["git", "-C", cwd, *args], **kw)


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


def remove(main, wt, delete_branch, default, pr_heads=None, force=False, holder=None):
    """Unlock if needed, run `git worktree remove` (--force only for a --stale tree whose changes
    are saved), then delete the branch when allowed and safe. HEAD is never touched first. When
    git refuses, the tree stays exactly as it was: a lock this run took off is put back with its
    reason. A removal can also fail halfway, after git dropped the worktree: that is reported as
    such, with `holder` (else the branch) as the place that has the work.

    Return (error text or None, note about the branch)."""
    path, branch, head = wt["path"], wt["branch"], wt["head"]
    unlocked = False
    if wt["locked"]:
        if git(main, "worktree", "unlock", path, unbounded=True)[0] != 0:
            return "git worktree unlock refused (kept)", ""
        unlocked = True
    code, _ = git(main, "worktree", "remove", *(["--force"] if force else []), path, unbounded=True)
    if code != 0:
        return removal_failure(main, wt, unlocked, holder or branch), ""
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


def removal_failure(main, wt, unlocked, holder):
    """What a failed `git worktree remove` left behind, after putting the lock back."""
    path = wt["path"]
    code, out = git(main, "worktree", "list", "--porcelain", "-z", unbounded=True)
    if code == 0 and f"worktree {path}" not in out.split("\0"):
        return f"partly removed; folder left at {path}" + (f"; the work is on {holder}" if holder else "")
    if unlocked:
        reason = wt["locked"] if isinstance(wt["locked"], str) else None
        if git(main, "worktree", "lock", *(["--reason", reason] if reason else []), path, unbounded=True)[0] != 0:
            return "git worktree remove refused (kept, but the lock could not be put back)"
    return "git worktree remove refused (kept as it was)"


# --stale: agent trees that nobody works in any more.


class Keep(Exception):
    """The tree stays, for the reason given."""


def is_agent_tree(path):
    """True for a folder named `agent-*` under a `.claude/worktrees` folder, at any depth, that
    is not inside another checkout there (such as a folder below an agent tree)."""
    parts = real(path).split(os.sep)
    if not parts[-1].startswith("agent-"):
        return False
    for i in range(len(parts) - 2, 0, -1):  # the nearest .claude/worktrees above the folder
        if parts[i] == "worktrees" and parts[i - 1] == ".claude":
            return not any(os.path.lexists(os.sep.join([*parts[:j + 1], ".git"]))
                           for j in range(i + 1, len(parts) - 1))
    return False


def stale_since(path, head):
    """The newest sign of work that no passing git command moves: the commit time of HEAD, the
    newest entry of the tree's HEAD reflog, and the creation of the worktree (its `commondir`
    file is written once). None when neither commit nor reflog time can be read, or when the
    creation time or an existing reflog cannot be read."""
    times = []
    code, out = quiet_git(path, "log", "--no-show-signature", "-1", "--format=%ct", head)
    if code == 0 and out.strip().isdigit():
        times.append(int(out.strip()))
    if not times:
        return None
    # From here on, a sign that is there but cannot be read means that nobody knows.
    code, gitdir = quiet_git(path, "rev-parse", "--absolute-git-dir")
    if code != 0:
        return None
    gitdir = gitdir.strip()
    try:
        times.append(os.stat(os.path.join(gitdir, "commondir")).st_mtime)
        with open(os.path.join(gitdir, "logs", "HEAD"), "rb") as f:
            lines = f.read().splitlines()
    except FileNotFoundError as e:
        if os.path.basename(e.filename or "") != "HEAD":
            return None
        lines = None  # no reflog file: none, or a ref storage that keeps it elsewhere
    except OSError:
        return None
    if lines is None:
        code = quiet_git(path, "reflog", "exists", "HEAD")[0]  # without this, git shows the branch's reflog
        if code == 1:
            return max(times)
        code, out = quiet_git(path, "log", "--no-show-signature", "-g", "-1", "--date=unix", "--format=%gd", "HEAD")
        entry = re.search(r"\{(\d+)\}", out) if code == 0 else None
    elif lines:
        # Read here: git skips a line it cannot parse and then shows the branch's reflog.
        entry = re.match(rb"[0-9a-f]{40,64} [0-9a-f]{40,64} [^\t]*> (\d+) [+-]\d{4}(?:\t|$)", lines[-1])
    else:
        return max(times)  # `git reflog expire` leaves an empty file
    if not entry:
        return None
    return max(*times, int(entry.group(1)))


def quiet_git(path, *args, **kw):
    """git that runs no hook, does not refresh the index, and compares files by all it can,
    whatever the repo's settings say: a missed change is lost work."""
    return run(["git", "--no-optional-locks", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-c", "core.checkStat=default", "-c", "core.trustctime=true", "-C", path, *args], **kw)


def must(path, *args, **kw):
    errors = []
    code, out = quiet_git(path, *args, errors=errors, **kw)
    if code != 0:
        name = next(a for a in args if not a.startswith("-"))
        why = " ".join(" ".join(errors).split())
        raise Keep(f"git {name} failed" + (f": {why}" if why else ""))
    return out


def working_blob(path, rel):
    """The object id git would store for the file as it is now, or None when there is no file."""
    full = os.path.join(path, rel)
    if os.path.islink(full):
        with tempfile.NamedTemporaryFile() as f:
            f.write(os.fsencode(os.readlink(full)))
            f.flush()
            return must(path, "hash-object", "--no-filters", f.name).strip()
    if not os.path.isfile(full):
        return None
    return must(path, "hash-object", "--", rel).strip()


def same_as_main(main, tree, rel):
    """True when removing the tree's file loses nothing, because the main checkout has it too."""
    mine, theirs = os.path.join(tree, rel), os.path.join(main, rel)
    if _inside(real(theirs), real(tree)):
        return False  # the main copy is a link into this tree
    try:
        if os.path.islink(mine):
            return ((os.path.islink(theirs) and os.readlink(mine) == os.readlink(theirs))
                    or (os.path.exists(theirs) and real(mine) == real(theirs)))
        return os.path.isfile(mine) and os.path.isfile(theirs) and filecmp.cmp(mine, theirs, shallow=False)
    except OSError:
        return False


def unreadable(error):
    raise Keep(f"cannot read {error.filename}")


def ignored_files(main, tree, rel, allow, differ):
    """The files of one ignored entry that equal the main copy. The others that are not junk
    go into `differ`; the walk stops once that list is long enough to report."""
    def junk(path):
        return WORKER_PIDS in path.split("/") or is_junk(path, allow)

    rel = rel.rstrip("/")
    if junk(rel):
        return []
    full = os.path.join(tree, rel)
    if os.path.islink(full) or not os.path.isdir(full):
        files = [rel]
    else:
        files = []
        for dirpath, dirnames, filenames in os.walk(full, onerror=unreadable):
            check_budget()
            base = os.path.relpath(dirpath, tree)
            dirnames[:] = [d for d in dirnames if not junk(f"{base}/{d}")]
            links = [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]
            files += [f"{base}/{n}" for n in filenames + links if not junk(f"{base}/{n}")]
    equal = []
    for name in files:
        if len(differ) > 3:
            break
        check_budget()
        (equal if same_as_main(main, tree, name) else differ).append(name)
    return equal


def nested_repo(path):
    """The first folder below the tree that has its own `.git`, or None."""
    for dirpath, dirnames, filenames in os.walk(path, onerror=unreadable):
        check_budget()
        if dirpath == path:
            dirnames[:] = [d for d in dirnames if d != ".git"]
        elif ".git" in dirnames or ".git" in filenames:
            return os.path.relpath(dirpath, path)
    return None


def fingerprint(path, rel):
    """(facts that change when the file changes, mtime). A deleted file has no facts, and the
    time of the nearest folder that still exists stands for the time of the deletion."""
    full = os.path.join(path, rel)
    try:
        st = os.lstat(full)
        return (st.st_mode, st.st_size, st.st_mtime_ns), st.st_mtime
    except (FileNotFoundError, NotADirectoryError):
        while not os.path.isdir(full):
            full = os.path.dirname(full)
        return None, os.stat(full).st_mtime


def gitlinks(listing, oid_field):
    """{path: object id} of the submodule entries (mode 160000) in `ls-files -s -z` or
    `ls-tree -r -z` output, whose object id is the field at `oid_field` before the tab."""
    links = {}
    for entry in listing.split("\0"):
        meta, _, rel = entry.partition("\t")
        if meta.startswith("160000 "):
            links[rel] = meta.split()[oid_field]
    return links


def inspect(main, path, head, allow):
    """What a removal of the tree would have to save. Raise Keep when it cannot all be saved.
    The slow look for a nested repo is not part of it: see no_nested_repo.

    Return a dict: save (paths for the rescue commit), force (git would refuse a plain
    removal), prints (fingerprint of every changed file), newest (the newest mtime of the
    changed and untracked files, or 0) and contained (HEAD is on a branch or a remote ref)."""
    gitdir = must(path, "rev-parse", "--absolute-git-dir").strip()
    for name, what in OPERATIONS:
        if os.path.lexists(os.path.join(gitdir, name)):
            raise Keep(f"a {what} is in progress")
    if os.path.lexists(os.path.join(gitdir, "index.lock")):
        raise Keep("index.lock exists (a git command runs or died here)")
    modules = os.path.join(gitdir, "modules")
    if os.path.isdir(modules) and os.listdir(modules):
        raise Keep("holds the git data of a submodule")
    for entry in must(path, "ls-files", "-v", "-z").split("\0"):
        if entry and (entry[0] == "S" or entry[0].islower()):
            raise Keep(f"index flags hide changes (assume-unchanged or skip-worktree): {entry[2:]}")

    # A rescue commit cannot keep a submodule entry: the folder has no file to add. The entries
    # are compared here, because settings can hide a submodule from git status.
    staged_links = gitlinks(must(path, "ls-files", "-s", "-z"), 1)
    head_links = gitlinks(must(path, "ls-tree", "-r", "-z", "--full-tree", head), 2)
    links = sorted({*staged_links, *head_links})
    for rel in links:
        if staged_links.get(rel) != head_links.get(rel):
            raise Keep(f"a submodule entry was changed: {rel}")
    # git status lists nothing inside a submodule folder that was never initialized.
    for rel in staged_links:
        full = os.path.join(path, rel)
        if os.path.isdir(full) and os.listdir(full):
            raise Keep(f"submodule folder is not empty: {rel}")

    status = must(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching",
                  "--no-renames", "--ignore-submodules=none")
    save, left_out, ignored, force = [], [], [], False
    for entry in status.split("\0"):
        if not entry:
            continue
        xy, rel = entry[:2], entry[3:]
        if xy == "!!":
            ignored.append(rel)
            continue
        force = True
        if rel.rstrip("/") in links:
            raise Keep(f"a submodule entry was changed: {rel}")
        if xy in UNMERGED:
            raise Keep(f"unmerged files (a conflict): {rel}")
        if xy[0] in "AMT" and xy[1] != " ":
            staged = must(path, "--literal-pathspecs", "ls-files", "-s", "-z", "--", rel).split()
            if len(staged) < 2 or staged[1] != working_blob(path, rel):
                raise Keep(f"staged content that neither HEAD nor the file has: {rel}")
        parts = rel.rstrip("/").lower().split("/")
        if xy == "??" and WORKER_PIDS in rel.split("/"):
            left_out.append(rel)
        elif any(fnmatch.fnmatchcase(part, pat) for part in parts for pat in NEVER_JUNK):
            if xy != "??":
                raise Keep(f"an env or database file was changed: {rel}")
            if not same_as_main(main, path, rel):
                raise Keep(f"untracked env or database file that differs from the main checkout: {rel}")
            left_out.append(rel)
        else:
            save.append(rel)

    differ, equal = [], []
    for rel in ignored:
        if len(differ) <= 3:
            equal += ignored_files(main, path, rel, allow, differ)
    if differ:
        more = " ..." if len(differ) > 3 else ""
        raise Keep(f"ignored file(s) that differ from the main checkout: {', '.join(differ[:3])}{more}")

    prints, newest = {}, 0
    for rel in save + left_out:
        prints[rel], mtime = fingerprint(path, rel)
        newest = max(newest, mtime)
    for rel in equal:
        prints[rel] = fingerprint(path, rel)[0]
    contained = bool(must(path, "for-each-ref", "--count=1", "--contains", head, "refs/heads", "refs/remotes").strip())
    return {"save": sorted(save), "force": force, "prints": prints, "newest": newest, "contained": contained}


def no_nested_repo(path):
    """Raise Keep for a nested repo or an initialized submodule: `git add` saves only a link."""
    nested = nested_repo(path)
    if nested:
        raise Keep(f"holds a nested git repo or submodule: {nested}")


def tree_holds(path, commit, rels):
    """True when the commit has every named file as it is now, and none of the deleted ones."""
    held = {}
    for entry in must(path, "ls-tree", "-r", "-z", "--full-tree", commit).split("\0"):
        if entry:
            meta, _, name = entry.partition("\t")
            mode, _, oid = meta.split()
            held[name] = (mode, oid)
    for rel in rels:
        full = os.path.join(path, rel)
        mode, oid = held.get(rel, (None, None))
        if os.path.islink(full) != (mode == "120000") or working_blob(path, rel) != oid:
            return False
    return True


def rescue_commit(path, head, rels):
    """A commit of the named files on top of HEAD, built in a temporary index: the tree's own
    index and checkout stay as they are, no hook runs and nothing is signed."""
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(_env or os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"), **RESCUE_IDENTITY)
        must(path, "read-tree", head, env=env)

        def is_file(rel):
            full = os.path.join(path, rel)
            return os.path.islink(full) or os.path.isfile(full)

        # A path with no file (deleted, or now a folder) is taken out by name: adding a folder
        # with -f would bring in the ignored files inside. Its own files are in the list.
        gone = [r for r in rels if not is_file(r)]
        files = [r for r in rels if is_file(r)]
        if gone:
            must(path, "update-index", "--force-remove", "-z", "--stdin", env=env,
                 feed=b"".join(os.fsencode(r) + b"\0" for r in gone))
        if files:  # an empty path list would mean the whole tree
            spec = os.path.join(tmp, "paths")
            with open(spec, "wb") as f:
                f.write(b"".join(os.fsencode(r) + b"\0" for r in files))
            must(path, "--literal-pathspecs", "add", "-A", "-f", f"--pathspec-from-file={spec}",
                 "--pathspec-file-nul", env=env)
        tree = must(path, "write-tree", env=env).strip()
        message = f"rescue {os.path.basename(path)} {datetime.date.today().isoformat()}"
        return must(path, "commit-tree", "--no-gpg-sign", tree, "-p", head, "-m", message, env=env).strip()


def only_saved(path, head, commit, rels):
    """Raise Keep when the commit changes anything that was not meant to be saved."""
    changed = must(path, "diff-tree", "-r", "-z", "--no-renames", "--name-only", head, commit).split("\0")
    extra = sorted(set(filter(None, changed)) - set(rels))
    if extra:
        raise Keep(f"the rescue commit would hold more than was judged: {', '.join(extra[:3])}")


def rescue_names(path):
    base = f"rescue/{os.path.basename(path)}"
    return [base, *(f"{base}-{n}" for n in range(2, 10))]


def branch_commit(path, name):
    code, out = quiet_git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}")
    return out.strip() if code == 0 else None


def save_branch(path, head, commit):
    """The rescue branch that now holds the commit. An earlier rescue of the same files on the
    same HEAD is used again; no existing branch is ever moved. Raise Keep when none can."""
    def content(c):
        return quiet_git(path, "rev-parse", f"{c}^{{tree}}", f"{c}^")[1]

    for name in rescue_names(path):
        old = branch_commit(path, name)
        if old and (old == commit or (commit != head and content(old) == content(commit))):
            return name
    for name in rescue_names(path):
        # An empty old value makes update-ref fail when the branch exists.
        if quiet_git(path, "update-ref", f"refs/heads/{name}", commit, "")[0] == 0:
            if branch_commit(path, name) != commit:
                raise Keep(f"{name} does not point at the rescue commit")
            return name
    raise Keep(f"no branch could be created ({rescue_names(path)[0]} and -2 to -9)")


def rescue(wt, main=None, allow=None, snap=None):
    """Keep the unsaved work of a worktree on a local branch.

    Return (branch or None, error or None); (None, None) means nothing needed saving."""
    path, head = wt["path"], wt["head"]
    try:
        if snap is None:
            main = main or list_worktrees(path)[0]["path"]
            snap = inspect(main, path, head, ignored_ok_list() if allow is None else allow)
            no_nested_repo(path)
        if not snap["save"] and snap["contained"]:
            return None, None
        commit = head
        if snap["save"]:
            commit = rescue_commit(path, head, snap["save"])
            only_saved(path, head, commit, snap["save"])  # before any branch names it
            if not tree_holds(path, commit, snap["save"]):
                raise Keep("the rescue commit does not hold the files as they are")
        return save_branch(path, head, commit), None
    except (Keep, OSError) as e:
        return None, str(e)


def judge_stale(main, wt, cwds, days, now, default, allow):
    """Return (snapshot, idle days) for a tree to remove, or raise Keep."""
    path = wt["path"]
    if wt["bare"]:
        raise Keep("bare repository")
    if wt["branch"] and wt["branch"] == default:
        raise Keep("on the default branch (never judged)")
    if not os.path.isdir(path):
        raise Keep("folder is missing")
    if wt["locked"] and not (isinstance(wt["locked"], str) and wt["locked"].startswith(AGENT_LOCK)):
        shown = f" ({wt['locked']})" if isinstance(wt["locked"], str) else ""
        raise Keep(f"locked by something other than a Claude Code agent{shown}")
    if not wt["head"] or not wt["head"].strip("0"):
        raise Keep("no HEAD commit")

    def age(touched):
        if now - touched < days * 86400:
            raise Keep(f"worked on {max(0, int((now - touched) // 3600))} h ago")
        return int((now - touched) // 86400)

    touched = stale_since(path, wt["head"])
    if touched is None:
        raise Keep("cannot tell when it was last worked on")
    age(touched)
    busy = is_busy(path, cwds)
    if busy is None:
        raise Keep("cannot tell whether a process is inside (lsof failed)")
    if busy:
        raise Keep("a process has its working directory inside")
    snap = inspect(main, path, wt["head"], allow)
    idle = age(max(touched, snap["newest"]))
    no_nested_repo(path)  # the slow walk, only for a tree that would otherwise go
    return snap, idle


def unchanged(main, wt, snap, allow, branch):
    """True when nothing moved since the tree was judged and its work saved, the rescue branch
    still holds that work, and HEAD is on a branch or a remote ref. A check that cannot run
    counts as a change."""
    path = wt["path"]
    try:
        no_nested_repo(path)  # the slow walk first: what changes during it is seen below
        if snap["save"] and not (branch and tree_holds(path, f"refs/heads/{branch}", snap["save"])):
            return False
        fresh = inspect(main, path, wt["head"], allow)
    except (Keep, OSError):
        return False
    if not fresh["contained"] or any(fresh[k] != snap[k] for k in ("save", "force", "prints")):
        return False
    now = next((w for w in list_worktrees(main) or [] if w["path"] == path), None)
    if now is None or any(now[k] != wt[k] for k in ("head", "branch", "locked")):
        return False
    return is_busy(path, busy_dirs()) is False  # last: directly before the removal


def position_file(main):
    return os.path.join(orch_state.state_dir(), "stale-sweep", orch_state.project_slug(main) + ".json")


def read_position(main):
    """The sort key of the tree where the last run with a budget stopped, or None."""
    try:
        with open(position_file(main), encoding="utf-8") as f:
            key = json.load(f)["after"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    ok = isinstance(key, list) and len(key) == 3 and [type(k) in t for k, t in
                                                      zip(key, ((bool,), (int, float), (str,)))] == [True] * 3
    return key if ok else None


def write_position(main, key):
    """Keep the place for the next run; None forgets it. A state folder that cannot be written
    only means that the next run starts at the oldest tree again."""
    try:
        if key is None:
            os.remove(position_file(main))
        else:
            orch_state.write_json_atomic(position_file(main), {"after": key})
    except OSError:
        pass


def run_stale(args, trees, main_path, default):
    """Handle --stale. Exit 0, or 5 when the budget ran out (what was done is still printed)."""
    lines, removable, to_save, removed, rescued, kept, looked, code = [], 0, 0, 0, 0, 0, 0, 0
    finished = current = None
    agents = [wt for wt in trees[1:] if is_agent_tree(wt["path"])]
    others = len(trees) - 1 - len(agents)
    try:
        allow = ignored_ok_list()
        cwds = busy_dirs()
        now = time.time()
        ages = {wt["path"]: (stale_since(wt["path"], wt["head"]) if os.path.isdir(wt["path"]) else None)
                for wt in agents}

        def key(wt):
            touched = ages[wt["path"]]
            return [touched is None, touched or 0, wt["path"]]

        # Oldest first, so that a short budget still makes progress. A run with a budget goes on
        # after the tree where the last one stopped, so that trees that stay cannot use it all up.
        agents.sort(key=key)
        after = read_position(main_path) if args.budget else None
        if after:
            agents = [wt for wt in agents if key(wt) > after] + [wt for wt in agents if key(wt) <= after]
        for wt in agents:
            current = None
            check_budget()
            current = key(wt)
            label = f"{wt['path']} [{wt['branch'] or '(detached)'}]"
            branch = None
            try:
                snap, idle = judge_stale(main_path, wt, cwds, args.stale, now, default, allow)
                reason = f"idle {idle} days"
                if not args.apply:
                    removable += 1
                    if snap["save"] or not snap["contained"]:
                        to_save += 1
                        free = next((n for n in rescue_names(wt["path"]) if not branch_commit(main_path, n)),
                                    "a rescue branch (all names are taken: it would stay)")
                        what = f"{len(snap['save'])} changed file(s)" if snap["save"] else "HEAD"
                        reason += f"; {what} would be kept on {free}"
                    lines.append(f"REMOVE  {label}: {reason}")
                else:
                    branch, error = rescue(wt, main_path, allow, snap)
                    if error:
                        raise Keep(f"rescue failed: {error}")
                    rescued += 1 if branch else 0
                    if not unchanged(main_path, wt, snap, allow, branch):
                        raise Keep("changed while it was being checked and rescued")
                    holder = branch or wt["branch"] or quiet_git(
                        wt["path"], "for-each-ref", "--count=1", "--format=%(refname)", "--contains", wt["head"],
                        "refs/heads", "refs/remotes")[1].strip()
                    check_budget()
                    error, _ = remove(main_path, wt, False, default, force=snap["force"], holder=holder)
                    if error and error.startswith("partly removed"):
                        branch = None  # the message names where the work is
                    if error:
                        raise Keep(error)
                    removed += 1
                    saved = f"; work kept on {branch}" if branch else ""
                    lines.append(f"REMOVED {label}: {reason}{saved}")
            except (Keep, OSError) as e:
                kept += 1
                saved = f" (work saved on {branch})" if branch else ""
                lines.append(f"KEEP    {label}: {e}{saved}")
            except BudgetExceeded:
                if branch:
                    lines.append(f"KEEP    {label}: the budget ran out (work saved on {branch})")
                raise
            looked += 1
            finished = current
        if args.apply:
            write_position(main_path, None)
    except BudgetExceeded:
        code = 5
        # After the last finished tree; after the unfinished one when none was finished, so that
        # a tree larger than the budget is not tried first again.
        if args.apply and (finished or current):
            write_position(main_path, finished or current)
        lines.append(f"STOPPED the budget ran out, {len(agents) - looked} agent tree(s) not finished")
    if not args.quiet:
        for line in lines:
            print(line)
    if args.apply:
        summary = f"worktree sweep --stale: removed {removed}, rescued {rescued}, kept {kept}"
    else:
        summary = (f"worktree sweep --stale (dry run): {removable} removable, "
                   f"{to_save} of them after a rescue, {kept} kept")
    if others:
        summary += f", {others} other worktree(s) not agent trees"
    if code:
        summary += " (stopped: the budget ran out)"
    print(summary)
    return code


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
    global _deadline, _env
    _deadline = None
    try:
        return _main_cli(argv)
    except BudgetExceeded:
        print("worktree_sweep: timeout (budget ran out)", file=sys.stderr)
        return 5
    finally:
        _deadline = None
        _env = None


def _main_cli(argv=None):
    global _deadline, _env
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
    ap.add_argument("--stale", type=float, metavar="DAYS",
                    help="remove agent worktrees idle for DAYS, keeping unsaved work on a rescue/ branch")
    args = ap.parse_args(argv)
    if args.stale is not None:
        if args.done or args.idle is not None or args.orphans or args.include_locked:
            ap.error("--stale does not go with --done, --idle, --orphans or --include-locked")
        if not math.isfinite(args.stale) or args.stale < 0:
            ap.error("--stale takes a number of days, 0 or more")
        _env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION}
        _env["GIT_OPTIONAL_LOCKS"] = "0"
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
    if args.stale is not None:
        return run_stale(args, trees, main_path, default)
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
