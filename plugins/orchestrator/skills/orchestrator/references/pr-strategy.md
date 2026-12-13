# PR strategy

Read this when you brief a feature or choose how its work becomes PRs.

## Ask

If the priorities file header has no `PR strategy:` line, ask once with `AskUserQuestion`.
Options, the first one recommended:

1. One PR per feature (Recommended): many tasks on one branch, one review, one PR.
2. One PR per task: each task has its own branch, PR and review rounds.

Write the answer as the `PR strategy:` header line. With no answer, use one PR per feature.

## One PR per feature

1. Pick one feature branch from origin/main. Name it in every brief.
2. Workers build the tasks one after another on that branch. Each commits, pushes the
   branch, comments on its task and opens no PR. Only one worker edits the branch at a time.
3. When the last task is done, start a `general-purpose` agent with `model: "sonnet"` that
   runs `/code-review high` and `/simplify` on one range, and returns the findings. Do
   not run it in your own session (its reviewer agents inherit your model), and do not
   hand it to a worker. Review covers only unreviewed commits. For the first round
   there is no last reviewed head, so the range starts at origin/<base>. The range rules are
   in `references/pr-rules.md` ("Review gate").
4. Send the confirmed findings to a fix worker, `sonnet` unless a failure signal or a
   one-way door says `opus` (the brief names it with a one-line reason). The worker clears
   them and runs `/simplify`. Run both skills again on the new fix commits at `medium` effort
   (the first round on the whole branch is `high`), with the range ending at the new head
   (every later commit moves it). At most 2 fix rounds;
   then the PR goes to me with the remaining findings listed. The 2-round cap is for fixing
   findings; a new head still needs a skill run first (`references/pr-rules.md`, "Review gate").
5. A worker opens a draft PR. The draft rule, the evidence rules and the step labels
   (`references/pr-rules.md`) apply from here.

## One-way doors

A part that cannot be undone cleanly once it runs gets its own branch and PR. Examples:
dropping a column or table, deleting or rewriting data, a destructive production
migration. Merging that PR is then a deliberate commitment. Keep it out of the feature
branch, and run the same review gate on it.

## One PR per task

The old flow: each task has its own PR, a review after the worker reports it open, and
its own step labels from the start.
