# PR strategy

Read this when you brief a feature or choose how its work becomes PRs.

## Ask

If the priorities file header has no `PR strategy:` line, ask once with `AskUserQuestion`.
Options, the first one recommended:

1. One PR per feature (Recommended): many tasks on one branch, one review, one PR.
2. One PR per task: each task has its own branch, PR and review.

Write the answer as the `PR strategy:` header line. With no answer, use one PR per feature.

## One PR per feature

1. Pick one feature branch from origin/main. Name it in every brief.
2. Workers build the tasks one after another on that branch. Each one commits, pushes the
   branch and opens no PR. Only one worker edits the branch at a time.
3. The worker of the last task opens the draft PR. If the feature changes something visible,
   that worker also captures the evidence for the whole feature (`pr-rules.md`). From here, follow "From draft to merge" in
   the skill: the full review, the fix rounds, and the recorded review.

## One-way doors

A part that cannot be undone cleanly once it runs gets its own branch and PR. Examples:
dropping a column or table, deleting or rewriting data, a destructive production
migration. Merging that PR is then a deliberate commitment. Keep it out of the feature
branch. It takes the same path to the merge as every other PR, and `--risk` carries its risk in
one sentence. If it must merge after the feature, hold it with
`pr_ready.py hold <n> --after <feature PR>`. A hold needs the number of the feature PR. Until that
PR exists, do not record the review of the one-way door: set the hold first, then record.

## One PR per task

Each task has its own branch, draft PR and review from the start.
