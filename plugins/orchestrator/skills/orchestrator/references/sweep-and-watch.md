# Worktree sweep and PR watch

Scripts in the plugin's `scripts/` folder. The skill gives their folder as `<scripts>`.

## Worktree sweep

`python3 -I "<scripts>/worktree_sweep.py" [--apply] [--orphans] [--idle DAYS] [--include-locked] [--no-fetch] [--quiet] [--budget SECONDS]`

`python3 -I "<scripts>/worktree_sweep.py" [--apply] --done PATH_OR_AGENT_ID [...] [--no-fetch] [--quiet]`

`python3 -I "<scripts>/worktree_sweep.py" [--apply] --stale DAYS [--no-fetch] [--quiet] [--budget SECONDS]`

The default is a dry run. It prints one line per worktree: `REMOVE` with the reason, or `KEEP` with the reason, then a summary line. The launch sweep prints only that summary.

### After a worker report: `--done`

Run `python3 -I "<scripts>/worktree_sweep.py" --apply --done <worktree path>` after each worker report, instead of removing the worktree by hand. Claude Code locks an agent worktree with a reason that names the pid of the session, so the lock outlives the agent and the general sweep keeps the tree. `--done` handles exactly the named worktrees and nothing else (no other worktree, no orphans). `--done` trusts the caller: it ignores a lock that starts with `claude agent` without checking whether that agent still runs, so use it only for an agent whose completion notice has arrived. A tree named twice counts once. A name is a path, a folder name (`<id>` or `agent-<id>`), or the agent id that follows `agent ` in the lock reason, and it must match exactly one linked worktree.

A named worktree is removed, and unlocked first if it is locked, only when all of these hold:

- it is not the main worktree and its branch is not the default branch
- it is clean under the ignored-file rules below
- its HEAD is contained in a remote-tracking ref (the run fetches first unless `--no-fetch`), or it is exactly the head commit of a merged PR, or of a closed PR while the tree is on its branch (that branch then stays, because it holds the commits). This covers a squash-merged or closed PR whose remote branch was deleted. `gh` is asked only then, once per run; when gh fails, the tree stays
- it has no lock, or a lock whose reason starts with `claude agent` (Claude Code writes `claude agent <name> (pid <n> start <ctime in UTC>)`). Any other lock keeps the tree, and the `KEEP` line says to unlock it by hand
- no process has its working directory inside it (when that check cannot run, it stays)

Work that is on no remote-tracking ref and in no PR head is never removed. The local branch is deleted under the branch rule below. `--done` does not go with `--idle`, `--orphans` or `--include-locked`. It exits 6 when it keeps any named worktree, so read the `KEEP` line.

### Agent trees that nobody touched: `--stale`

The watchdog runs `--stale 1 --apply` at most once an hour for each repo, so you do not run it yourself. It looks only at worktrees in a folder named `agent-*` under a `.claude/worktrees` folder. It removes one when nobody worked in it for a day and no process is inside it. A tree that you made yourself is never touched, and no branch is ever deleted.

Unsaved work is kept first. Uncommitted files go into a commit on the local branch `rescue/<folder>`, and when that name is taken, on `rescue/<folder>-2` and so on. When only unpushed commits are left, that branch points at them. Nothing is pushed. A tree stays when its work cannot be kept that way: for example an `.env*` or database file that differs from the copy in the main checkout, an ignored file that is not junk, a nested repo, a submodule with files, or a rebase or merge in progress. Run the command without `--apply` to see the reason for each tree.

To continue rescued work, look at it with `git show --stat rescue/<folder>`, then start a fresh worktree from that branch with `git worktree add -b <new branch> <path> rescue/<folder>`. A rescue commit can hold a secret in a file that nobody ignored. Before you push work from such a branch, look for secrets in the files that `git show --stat` lists. The launch sweep prints how many `rescue/*` branches exist. Delete such a branch only when its work is merged or I say so.

### General sweep

The general sweep cleans the trees of merged or closed PRs. A worktree is removed only when all of these hold:

- it is not the main worktree, and its branch is not the default branch
- a PR of its branch covers its HEAD, and that PR is merged or closed. A PR covers HEAD only when its head commit is HEAD or HEAD is an ancestor of it; when the PR head commit is missing, the sweep fetches `pull/<n>/head` (not with `--no-fetch`). No other PR of the same branch name counts, so a follow-up commit after a merge, or a branch name reused fresh from the default branch, keeps the tree. When a PR cannot be checked, the tree stays. `gh` is asked once per run (`gh pr list --state all --limit 300`) and the answer is matched here by head branch, by the same repo owner as the base repo, and by the head commit. When gh fails, times out (20 seconds) or the list is full with no match, the state is unknown and every worktree stays
- it has no uncommitted or untracked files, and no ignored file that is not junk. Ignored files are listed too (`git status --ignored`), because `git worktree remove` deletes them. The junk list is `node_modules`, `.pnpm-store`, `dist`, `build`, `out`, `coverage`, `.turbo`, `.moon/cache`, `.next`, `.astro`, `__pycache__`, `.pytest_cache`, `*.log` and `.DS_Store`; the config key `sweep_ignored_ok` replaces it. A file named `.env*` or a database file (`*.db`, `*.sqlite*`) is never junk. The `KEEP` line names what kept the tree
- it is not locked (see `--include-locked`)
- no commit of the branch is missing from the remote or from the PR
- no process has its working directory inside it (one `lsof` call for all worktrees, 20 seconds; when the check cannot run, the worktree stays)

### Removal and branches

`--apply` runs `git worktree remove` without `--force` and never detaches HEAD first. When git refuses, the tree stays exactly as it was (a lock that the run took off is put back with its reason) and the `KEEP` line says so. Then it runs `git worktree prune`. The main worktree is never touched.

The local branch is deleted only after a removal for a merged or closed PR or with `--done`, and only when the branch still points at the removed HEAD and that commit is contained in a remote-tracking ref or in the default branch, or is exactly the head commit of a merged PR. Otherwise the branch stays and the `REMOVED` line says `branch kept`; a closed, unmerged PR head keeps it. A commit that is on no remote ref, not in the default branch and in no merged PR head is never force-deleted.

### Other options

- A locked worktree stays in the general sweep and the `KEEP` line says so. `--include-locked` opts in, and even then a worktree whose lock reason names a live pid stays. When the reason also gives the start time of that pid (`pid N start T`, as a plausible epoch in seconds or milliseconds, ISO 8601, or the ctime form `Mon Dec  8 10:00:00 2026` in UTC, as Claude Code writes it; `ps` is read in UTC too) and it differs by more than 60 seconds from the start time of the live process, the pid was reused and counts as dead. A dead or unnamed lock is unlocked before the removal.
- The fetch uses `--prune`, so a remote branch that was deleted no longer counts as pushed (unless `--no-fetch`).
- `--budget SECONDS` stops the whole run after that long with exit 5 (`sweep.sh` and the watchdog use it).
- `--idle DAYS` also removes a clean, fully pushed worktree that nobody touched for DAYS days. Its branch stays.
- A folder under `.claude/worktrees` that git no longer lists is an orphan, reported with its file count and size. A folder that contains or is inside a registered worktree is never an orphan; the scan judges its other children instead. A symlink is never followed, removed or counted as removed; when `.claude` or `.claude/worktrees` is itself a symlink, the scan stops there. An orphan is deleted only with `--apply --orphans`, only when no process is inside it, and only when no file or folder in it (the folder itself too) was modified in the last 24 hours.
- Exit codes: 0 done (also for a dry run), 1 not inside a git repo, 2 bad usage, 5 the budget ran out, 6 `--done` kept at least one named worktree.

A `KEEP` line names what to look at: a dirty tree or unpushed commits go to a worker or scout to list, never to a delete.

## PR watch

You do not start a watch for your own PRs. While the session is idle, the watchdog hook polls the open PRs of the current user in this repo (at most 50) and wakes the session with news. `references/hooks.md` lists what counts as news.

`pr_watch.py` is for a PR that the watchdog does not cover: one of another author, or one in another repo.

`python3 -I "<scripts>/pr_watch.py" [--snapshot] [--interval SECONDS] [--timeout SECONDS] [--repo OWNER/NAME] [NUMBER ...]`

One `gh api graphql` call reads many PRs: state, mergeable, check rollup, review decision, unresolved review threads, comment and review counts, labels and the head sha. With no numbers it reads all open PRs of the current user.

- `--snapshot` prints one line per PR and exits 0.
- Without it, the script takes a first snapshot as the baseline, polls every `--interval` seconds (default 60), and exits when a PR changes. It prints one line per change found in that poll, highest priority first. Each poll is compared with the poll before it (the baseline rolls forward), so a check that fails, recovers and fails again is seen each time.

| Exit | Meaning |
|---|---|
| 0 | snapshot printed |
| 2 | bad usage |
| 3 | `--timeout` passed with no change (it overshoots by a few seconds at most) |
| 4 | `gh` failed 3 times in a row |
| 10 | a check failed |
| 11 | a review, comment or new unresolved thread arrived, or the review decision changed |
| 12 | a merge conflict appeared |
| 13 | a PR merged (also at once, when every watched PR is already merged at the start) |
| 14 | a PR closed without merging (also at once, when every watched PR is already closed at the start) |
| 15 | the review decision changed in another way: an approval was dismissed, or it fell back to review required or none |
| 16 | a draft PR became ready for review |
| 17 | a new head commit (a push) |
| 18 | every check passes on the current head |

When several things change at once, every change gets its own line in this order, and the first code of this order is the exit code: 13, 14, 12, 10, 11, 15, 16, 17, 18. A `mergeable` of UNKNOWN (GitHub is still computing it) is no news: the last known value stays, so a standing conflict does not fire 12 again.

Every failure goes to stderr. When the search of open PRs hits its cap of 50, it warns on stderr; pass numbers to watch more.

Start it with `run_in_background`, so the session wakes only on a change. When it exits, read every line it printed, not only the first, because a green-checks line (18) can stand under a higher code. Act on each line and start it again.

## Follow-ups

`python3 -I "<scripts>/followups.py" [--days N] [--repo OWNER/NAME] [--label NAME ...] [--count] [--snooze NUMBER DAYS]`

Lists the user's open items that wait with no activity, one line each with the idle age and the next step:

- a PR of the user with a waiting label (default `ready for review`; repeat `--label` to use other labels)
- an issue assigned to the user that has an open linked PR

An item is listed when it had no update for `--days` days (default 3). `--count` prints only the number. `--snooze NUMBER DAYS` hides that number for DAYS days; the snooze is kept in `followups.json` in the state folder (`ORCHESTRATOR_STATE_DIR`, default `~/.claude/orchestrator-state`, read through `scripts/orch_state.py`). Exit codes: 0 done, 2 bad usage, 4 `gh` failed.

`sweep.sh` prints the count as one `follow-ups:` line at launch. It stops the worktree dry run and this count after 25 seconds each (`SWEEP_TIME_LIMIT` overrides the limit) and prints `sweep: skipped (timeout)` (or `follow-ups: skipped (timeout)`). When it is not zero, run the script and handle the oldest item first: nudge a reviewer, hand a fix agent the failing check, or ask the user to merge a PR that is ready. Snooze an item only when the user says to wait.
