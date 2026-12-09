# Worktree sweep and PR watch

Two scripts in the plugin's `scripts/` folder. The skill gives their folder as `<scripts>`.

## Worktree sweep

`python3 -I "<scripts>/worktree_sweep.py" [--apply] [--orphans] [--idle DAYS] [--no-fetch] [--quiet]`

The default is a dry run. It prints one line per worktree: `REMOVE` with the reason, or `KEEP` with the reason, then a summary line. The launch sweep prints only that summary.

A worktree is removed only when all of these hold:

- the PR of its branch is merged or closed (asked from `gh`)
- it has no uncommitted or untracked files
- no commit of the branch is missing from the remote or from the PR
- no process has its working directory inside it (`lsof`; when the check cannot run, the worktree stays)

`--apply` removes: it detaches HEAD, unlocks a locked tree, runs `git worktree remove` without `--force`, deletes the local branch only when it is merged or its PR merged, then runs `git worktree prune`. The main worktree is never touched.

- `--idle DAYS` also removes a clean, fully pushed worktree that nobody touched for DAYS days. Its branch stays.
- A folder under `.claude/worktrees` that git no longer lists is an orphan. It is reported. It is deleted only with `--apply --orphans`, and only when no process is inside it.
- Exit codes: 0 done (also for a dry run), 1 not inside a git repo, 2 bad usage.

Run it with `--apply` after each worker report, instead of removing worktrees by hand. A `KEEP` line names what to look at: a dirty tree or unpushed commits go to a worker or scout to list, never to a delete.

## PR watch

`python3 -I "<scripts>/pr_watch.py" [--snapshot] [--interval SECONDS] [--timeout SECONDS] [--repo OWNER/NAME] [NUMBER ...]`

One `gh api graphql` call reads many PRs: state, mergeable, check rollup, review decision, unresolved review threads, comment and review counts, labels and the head sha. With no numbers it reads all open PRs of the current user.

- `--snapshot` prints one line per PR and exits 0.
- Without it, the script takes a first snapshot as the baseline, polls every `--interval` seconds (default 60), and exits with a one-line reason when a PR changes against the baseline.

| Exit | Meaning |
|---|---|
| 0 | snapshot printed |
| 2 | bad usage |
| 3 | `--timeout` passed with no change |
| 4 | `gh` failed 3 times in a row |
| 10 | a check failed |
| 11 | a review, comment or new unresolved thread arrived, or the review decision changed |
| 12 | a merge conflict appeared |
| 13 | a PR merged |
| 14 | a PR closed without merging |

Start it with `run_in_background` for the `ready for review` PRs, so the session wakes only on a change. When it exits, act on the reason (fix worker for 10, 11 and 12; record the merge for 13) and start it again. Use `--snapshot` for a status report instead of repeated `gh pr view` calls.

## Follow-ups

`python3 -I "<scripts>/followups.py" [--days N] [--repo OWNER/NAME] [--label NAME ...] [--count] [--snooze NUMBER DAYS]`

Lists the user's open items that wait with no activity, one line each with the idle age and the next step:

- a PR of the user with a waiting label (default `ready for review`; repeat `--label` to use other labels)
- an issue assigned to the user that has an open linked PR

An item is listed when it had no update for `--days` days (default 3). `--count` prints only the number. `--snooze NUMBER DAYS` hides that number for DAYS days; the snooze is kept in `followups.json` in the state folder (`ORCHESTRATOR_STATE_DIR`, default `~/.claude/orchestrator-state`). Exit codes: 0 done, 2 bad usage, 4 `gh` failed.

`sweep.sh` prints the count as one `follow-ups:` line at launch. When it is not zero, run the script and handle the oldest item first: nudge a reviewer, hand a fix worker the failing check, or ask the user to merge. Snooze an item only when the user says to wait.
