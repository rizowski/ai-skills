# PR strategy

Read this when you brief a feature or choose how its work becomes PRs.

## Ask

If the priorities file header has no `PR strategy:` line, ask once with `AskUserQuestion`.
Options, the first one recommended:

1. One PR per feature (Recommended): many tasks on one branch, one review, one PR.
2. One PR per task: each task has its own branch, PR and review rounds.

Write the answer as the `PR strategy:` header line. With no answer, write `PR strategy: one PR per feature` anyway, so the question is asked once.

## One PR per feature

1. Pick one feature branch from origin/main. Name it in every brief.
2. Workers build the tasks one after another on that branch. Each commits, pushes the
   branch, comments on its task and opens no PR (its brief says "Open no PR."). Only one worker edits the branch at a time.
   Each worker has its own worktree, and a worktree cannot check out a branch that another
   worktree holds. So the orchestrator detaches the finished worker's worktree
   (`git -C <worktree> checkout --detach`) before the next worker or a fix worker starts.
   Pushes use `git push origin <branch>`.
3. When the last task is done, run `/code-review high` on the whole branch.
4. A fix worker clears the confirmed findings and runs `/simplify`. Review the new head
   again after a fix for an important finding.
5. The orchestrator has a worker open the draft PR (its brief says "Open the draft PR."; `gh pr create --draft`), after the feature review and the fixes. The draft rule, the evidence rules and the step labels
   (`references/pr-rules.md`) apply from here.

## One-way doors

A part that cannot be undone cleanly once it runs gets its own PR. The feature PR merges first. Examples:
dropping a column or table, deleting or rewriting data, a destructive production
migration. Merging that PR is then a deliberate commitment. Keep it out of the feature
branch, and run the same review gate on it. A task that needs the one-way-door change to
work is not part of the feature; it goes into the one-way-door PR. That PR targets main. The
one-way-door work is built only after the feature PR merges, on a branch from origin/main;
never rebase and force push. Its build workers get "Open no PR."; the orchestrator runs
`/code-review high` on that branch; then one worker gets "Open the draft PR.". Its evidence
folder is named by its own branch. Until the PR opens, track the part in its task, not as a
PR. It opens only after the feature PR merges, so it never waits on merge order.

Under this strategy a task's PRs are the feature PR plus any one-way-door PR it owns (a task moved wholly into the one-way-door PR has that PR alone), so a
task is ready to close only when all of them are merged, and a one-way-door part with no PR yet is not ready (see `references/closing-tasks.md`).

## One PR per task

The old flow: each task has its own PR, a review after the worker reports it open, and
its own step labels from the start.
