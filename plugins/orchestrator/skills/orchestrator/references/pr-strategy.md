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
   branch, comments on its task and opens no PR. Only one worker edits the branch at a time.
   Each worker has its own worktree, and a worktree cannot check out a branch that another
   worktree holds. So the orchestrator detaches the finished worker's worktree
   (`git -C <worktree> checkout --detach`) before the next worker or a fix worker starts.
   Pushes use `git push origin <branch>`.
3. When the last task is done, run `/code-review high` on the whole branch.
4. A fix worker clears the confirmed findings and runs `/simplify`. Review the new head
   again after a fix for an important finding.
5. The orchestrator has a worker open the draft PR, after the feature review and the fixes. The draft rule, the evidence rules and the step labels
   (`references/pr-rules.md`) apply from here.

## One-way doors

A part that cannot be undone cleanly once it runs gets its own branch and PR. Its branch starts from the feature branch, or from origin/main once the feature PR has merged. It merges after the feature PR, and it carries `step: waiting on merge order` until then. Examples:
dropping a column or table, deleting or rewriting data, a destructive production
migration. Merging that PR is then a deliberate commitment. Keep it out of the feature
branch, and run the same review gate on it. A task that depends on a one-way-door change
waits until that PR merges, or builds on its branch and merges after it.

Under this strategy a task's PR is the feature PR, so a task is ready to close only when
the feature PR is merged (see `references/closing-tasks.md`).

## One PR per task

The old flow: each task has its own PR, a review after the worker reports it open, and
its own step labels from the start.
