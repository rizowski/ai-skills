#!/usr/bin/env python3
"""Remove finished git worktrees safely.

Usage: python3 -I worktree_sweep.py [--apply] [--orphans] [--idle DAYS]
                                    [--no-fetch] [--quiet] [--repo DIR]

Run it inside any folder of a repo. It needs git and gh. The default is a dry
run: it prints what it would remove and why every other worktree stays.

A worktree is removed only when ALL of these hold:
  - the PR of its branch is merged or closed (asked from gh),
  - the tree has no uncommitted or untracked files,
  - no commit of the branch is missing from the remote (or from the PR),
  - no process has its working directory inside the tree. When that check
    cannot run, the worktree stays.
With --idle DAYS, a clean and fully pushed worktree that nobody touched for
DAYS days is removed too (its branch stays).

The main worktree is never touched. Nothing is force-deleted: a branch is
deleted only when it is merged or its PR merged, and `git worktree remove` runs
without --force.

Folders under .claude/worktrees that git no longer lists are reported as
orphans. They are removed only with --apply --orphans, and only when no process
is inside them.

Exit codes: 0 done (also for a dry run), 1 not inside a git repo, 2 bad usage.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

DONE_STATES = ("MERGED", "CLOSED")


def run(args, cwd=None):
    """Run a command. Return (exit code, stdout). A missing program is code 127."""
    try:
        p = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return p.returncode, p.stdout


def git(cwd, *args):
    return run(["git", "-C", cwd, *args])


def real(path):
    return os.path.realpath(path)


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
                wt["locked"] = True
            elif key == "bare":
                wt["bare"] = True
        if wt["path"]:
            trees.append(wt)
    return trees


def busy_dirs():
    """Working directories of all processes, or None when lsof cannot say."""
    code, out = run(["lsof", "-a", "-d", "cwd", "-Fn"])
    if code not in (0, 1) or (code == 1 and not out):
        return None
    return [real(line[1:]) for line in out.splitlines() if line.startswith("n")]


def is_busy(path, cwds):
    """True or False, or None when the check could not run."""
    if cwds is None:
        return None
    root = real(path)
    return any(c == root or c.startswith(root + os.sep) for c in cwds)


def pr_info(main, branch):
    """The newest PR of a branch as a dict, None when there is none, False on error."""
    code, out = run(["gh", "pr", "list", "--head", branch, "--state", "all", "--limit", "10",
                     "--json", "number,state,headRefOid"], cwd=main)
    if code != 0:
        return False
    try:
        prs = json.loads(out)
    except ValueError:
        return False
    return max(prs, key=lambda p: p["number"]) if prs else None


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
    code, out = git(path, "branch", "-r", "--contains", head)
    return code == 0 and any(l.strip() and "->" not in l for l in out.splitlines())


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


def judge(main, wt, cwds, idle_days, now):
    """Return (remove, reason, delete_branch)."""
    path, branch, head = wt["path"], wt["branch"], wt["head"]
    if not os.path.isdir(path):
        return False, "folder is missing (git worktree prune clears it)", False
    busy = is_busy(path, cwds)
    if busy is None:
        return False, "cannot tell whether a process is inside (lsof failed)", False
    if busy:
        return False, "a process has its working directory inside", False
    code, out = git(path, "--no-optional-locks", "status", "--porcelain")
    if code != 0:
        return False, "git status failed", False
    if out.strip():
        return False, f"{len(out.splitlines())} uncommitted or untracked file(s)", False

    pr = pr_info(main, branch) if branch else None
    if pr is False:
        pr_note = "PR state unknown (gh failed)"
    elif branch is None:
        pr_note = "detached HEAD"
    elif pr is None:
        pr_note = "no PR for the branch"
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


def branch_merged(main, branch, default):
    code, out = git(main, "branch", "--merged", f"origin/{default}", "--format=%(refname:short)")
    return code == 0 and branch in out.split()


def remove(main, wt, delete_branch, default):
    """Detach, unlock, remove, then delete the branch when allowed. Return an error text or None."""
    path, branch = wt["path"], wt["branch"]
    if branch:
        git(path, "checkout", "--quiet", "--detach")
    if wt["locked"]:
        git(main, "worktree", "unlock", path)
    code, _ = git(main, "worktree", "remove", path)
    if code != 0:
        return "git worktree remove refused (kept)"
    if branch and delete_branch:
        # The PR merged (squash merges leave the branch "unmerged" to git), so -D is safe here.
        git(main, "branch", "-D", branch)
    elif branch and branch_merged(main, branch, default):
        git(main, "branch", "-d", branch)
    return None


def orphans(main, listed):
    """Folders under .claude/worktrees that git does not list."""
    base = os.path.join(main, ".claude", "worktrees")
    if not os.path.isdir(base):
        return []
    known = {real(w["path"]) for w in listed}
    found = []
    for name in sorted(os.listdir(base)):
        full = os.path.join(base, name)
        if os.path.isdir(full) and real(full) not in known:
            found.append(full)
    return found


def main_cli(argv=None):
    ap = argparse.ArgumentParser(description="Remove finished git worktrees safely.")
    ap.add_argument("--apply", action="store_true", help="remove (default is a dry run)")
    ap.add_argument("--orphans", action="store_true", help="with --apply: delete orphan folders")
    ap.add_argument("--idle", type=float, metavar="DAYS", help="also remove clean, pushed worktrees untouched for DAYS")
    ap.add_argument("--no-fetch", action="store_true", help="do not run git fetch first")
    ap.add_argument("--quiet", action="store_true", help="print only the summary line")
    ap.add_argument("--repo", default=".", help="folder inside the repo (default: current)")
    args = ap.parse_args(argv)
    if args.orphans and not args.apply:
        ap.error("--orphans needs --apply")

    trees = list_worktrees(args.repo)
    if not trees:
        print("worktree_sweep: not inside a git repo", file=sys.stderr)
        return 1
    main_path = trees[0]["path"]
    if not args.no_fetch:
        git(main_path, "fetch", "--quiet", "origin")
    default = default_branch(main_path)
    cwds = busy_dirs()
    now = time.time()

    lines, removable, kept, removed, errors = [], 0, 0, 0, 0
    for wt in trees[1:]:
        if wt["bare"]:
            continue
        ok, reason, del_branch = judge(main_path, wt, cwds, args.idle, now)
        name = wt["branch"] or "(detached)"
        if ok:
            removable += 1
            if args.apply:
                err = remove(main_path, wt, del_branch, default)
                if err:
                    errors += 1
                    lines.append(f"KEEP    {wt['path']} [{name}]: {err}")
                else:
                    removed += 1
                    lines.append(f"REMOVED {wt['path']} [{name}]: {reason}")
            else:
                lines.append(f"REMOVE  {wt['path']} [{name}]: {reason}")
        else:
            kept += 1
            lines.append(f"KEEP    {wt['path']} [{name}]: {reason}")

    orph = orphans(main_path, trees)
    orphans_removed = 0
    for path in orph:
        if is_busy(path, cwds) is not False:
            lines.append(f"ORPHAN  {path}: kept (a process is inside, or the check could not run)")
        elif args.apply and args.orphans:
            shutil.rmtree(path, ignore_errors=True)
            orphans_removed += 1
            lines.append(f"ORPHAN  {path}: removed")
        else:
            lines.append(f"ORPHAN  {path}: not listed by git (remove with --apply --orphans)")

    if args.apply:
        git(main_path, "worktree", "prune")

    if args.apply:
        summary = (f"worktree sweep: removed {removed}, kept {kept + errors}, "
                   f"orphan folders {len(orph)} ({orphans_removed} removed)")
    else:
        summary = (f"worktree sweep (dry run): {removable} removable, {kept} kept, "
                   f"{len(orph)} orphan folder(s). Run worktree_sweep.py --apply to remove")
    if not args.quiet:
        for line in lines:
            print(line)
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
