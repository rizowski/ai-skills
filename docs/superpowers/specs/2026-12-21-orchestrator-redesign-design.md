# Orchestrator redesign (4.0)

Approved by the user on 2026-12-21. Items marked *(my call)* were not discussed; check them.

## Why

- PRs stay in draft for days. No rule in the plugin takes a PR out of draft, new commits restart its review, and one-way-door PRs wait on an explanation nobody gives.
- Questions vanish. `askUserQuestionTimeout` is `60s`, 21 questions timed out in the-monorepo sessions, and nothing records them.
- Cleanup removes nothing: 74 extra worktrees in the-monorepo, 0 removable.
- Must-happen steps live in a 406-line instruction file.

## Goals

1. **PRs.** The user hears only about open PRs that are ready to merge. Code marks a PR ready when it has no conflict, its checks pass, one full review is recorded and nothing holds it. One-way doors follow the same path; their risk is one sentence in the report.
2. **No second review for small follow-ups.** Merging main, wording and generated files never need one.
3. **Watchdog.** It starts by itself, runs while the session lives, recycles every 30 minutes, covers drafts, and wakes the session on a change or a stalled PR.
4. **Ledger.** Unanswered questions, unfinished requests and decisions survive across sessions. An open item is asked again until the user picks: work on it, file it, or drop it.
5. **Tasks** close without asking once merged and, where it applies, deployed. More work reopens the same task with details.
6. **Models.** Every agent start names a role; the settings file decides the model or the handoff.
7. **Worktrees.** Agent worktrees untouched for a day are removed. Unsaved work goes to a local branch first.
8. **Pane.** Current work, PRs ready to merge, and questions. Nothing else.
9. **Shorter instructions** for Opus 5.6. Must-happen steps are code.

## Non-goals

The plugin never merges, deploys, migrates or force pushes. User-made worktrees are never touched. No new tracker types. The scoring and judging scripts do not change.

## Rules

**Ready.** Each PR has one blocker, computed from live data in this order: `conflict`, `checks failing`, `put back in draft`, `needs review`, `held by #N`, `held by question Q-N`, `checks running`, else `ready`. A hold can name only a PR or a ledger question, so it clears by itself and no free-text reason can go stale. Each blocker carries its age. Only a PR with a recorded review is ever marked ready, so the user's own drafts never change.

**Follow-up** *(my call on the limit)*. After a recorded review, new commits need no review while their changed lines total under 150. Commits already on the base branch, generated files, lock files and `*.md` do not count. When the agent changes behavior in fewer lines, it runs `rework`, which clears the review. After a rebase the review stands if the PR's whole diff is unchanged.

**Stalled** *(my call)*. A PR with the same blocker for 60 minutes wakes the session; repeats back off to 4 hours. A draft that never had a recorded review is reported at most 3 times for the same head in one session. A PR held by one that is ready and out of draft is not reported.

**Questions.** A question is saved when it is asked and resolved when it is answered, so a timeout, a crash or a closed session leaves it open. The timeout setting stays at 60s *(my call)*: with `never`, one unanswered question would stop all other work. The agent is told not to assume the answer. Open items come back at launch, and after 4 hours *(my call)* the next stop is blocked until they are asked. Code catches questions; the agent must record unfinished requests itself, because code cannot tell reliably whether a request is finished.

**After merge.** A merge opens a `landing` item. It closes with deploy evidence or "no deploy needed", and then the task closes.

**Stale worktrees.** Only folders named `agent-*` under a `.claude/worktrees` folder. Never one with a process inside or changes within 24 hours. Uncommitted files and unpushed commits are kept on a local branch `rescue/<name>`; nothing is pushed. A tree with a `.env*` or database file that differs from the main checkout's copy stays and is reported.

## Approaches

1. **Code for the must-happen steps, short instructions for judgment (picked).** More scripts to test, but the steps hold even when the agent forgets.
2. Better instructions only. Cheapest, but the worker limit already showed that instructions get ignored.
3. A separate always-on service. Works with no session open, but adds something to host, and nothing here needs it.

The user picked 1 by approving the design in conversation.

## Also needed

`Rizowskillc/the-monorepo` has its own ready check and finish gate that demand a review of every commit and count a generated 6,209-line snapshot. Both get the follow-up rule in a separate PR there.
