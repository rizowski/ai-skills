# PR rules: evidence, step labels, review ask

When you brief a worker on a visible change, or when a PR changes step, read this.

## Evidence location

Evidence images and videos are never committed on the PR branch and never appear in the PR
diff. They are only displayed in the PR body.

Under one PR per feature no PR exists while the tasks build. Each UI task captures its
evidence when it is built and saves it in one absolute folder, `<main checkout>/.orchestrator-evidence/<branch with / replaced by ->/` (the main checkout is the first `worktree` line of `git worktree list --porcelain`; shared by all worktrees, never committed, and not under `.git`, which a background worker may not write to), and reports the paths. The orchestrator adds `.orchestrator-evidence/` to `.git/info/exclude` once, at launch, if the repo does not ignore it. Workers never write under `.git`; they only check that the folder is ignored and report if not. The
worker that opens the PR takes the After again from the final head (or confirms each saved
After still matches it) before it pushes `pr-evidence-<n>`. Then it pushes the files to the
evidence branch and embeds them in the PR body, before the PR is marked ready.
Under one PR per task there is no saved folder: the worker pushes `pr-evidence-<n>` and
embeds the evidence when it opens the PR. A worker that runs after the PR is open (a fix for CI,
a conflict or review comments) takes the After again for any visible change, updates
`pr-evidence-<n>` and the PR body, and names the PR in its report and tracker comment.

Each PR gets its own orphan branch, `pr-evidence-<pr number>`. One branch per PR, because
workers cannot share one evidence branch: only one worktree can check out a branch, and a
push guard can allow only `git push origin <branch>`.

1. Open the PR first, to get its number.
2. Make a second worktree outside the repo:
   `git worktree add --detach ../<repo>-evidence-<pr>`, then in it
   `git switch --orphan pr-evidence-<pr>`.
3. Copy the files in, commit them, and run `git push origin pr-evidence-<pr>`.
4. Embed each image in the PR body as
   `![name](https://github.com/<owner>/<repo>/blob/pr-evidence-<pr>/<file>?raw=true)`.
   Link a video as `[name](same URL)`.
5. Show before and after side by side in a two-column table, before on the left, one row per screen and state.
   Never use links for images (a video gets a link under its poster image).
6. When done, remove the evidence worktree. Leave the branch on the remote.

Check: `gh pr diff <n> --name-only` lists no image or video file.

## Step labels

An open PR that the orchestrator or a worker still works on carries exactly one `step:`
label that names the current step. With one PR per feature, the labels apply once the PR
exists, so the branch has none while its tasks build. The feature PR opens as a draft with `step: building` while the evidence is pushed and CI
runs. When the evidence and green CI are in place, and any code commits made after the review were reviewed again, the orchestrator runs `gh pr ready <n>` and
swaps the label for `ready for review`. Set the label by where the work stands:

- `step: building`
- `step: code review`
- `step: fixing review`
- `step: design pass`
- `step: waiting on merge order` (the general label for any PR that must wait for another PR)

Create a missing label with `gh label create "<name>" --force`. Change the label at each
transition (worker start, review start, fix start, done):
`gh pr edit <n> --remove-label "<old>" --add-label "<new>"`.

## Draft rule

Workers open every PR with `gh pr create --draft`, under both strategies. The orchestrator
runs `gh pr ready <n>` when review, any re-review of new code commits, evidence and CI are done, right before the
`ready for review` label.

## Ask for review

When nothing is left to do on a PR, swap its step label for `ready for review`.
In the next message, ask me to review it, with the full PR URL. This is a "review" line in
"Waiting on you".

If the PR author is my own account, GitHub cannot request my review, so the label and the
chat ask replace it. Otherwise also run `gh pr edit <n> --add-reviewer <user>`.

## Watch after the ask

A PR labeled `ready for review` is not finished. Watch it until it merges or closes.

- Start a background poll, for example every 3 minutes:
  `gh pr list --label "ready for review" --json number,state,mergeable,statusCheckRollup`.
  Make it exit on a merge conflict (`mergeable` is `CONFLICTING`), a failed check, or a
  merge. The exit wakes you.
- When event subscriptions are available, prefer `gh event listen --resource <PR URL>
  --event com.github.pull_request.state.changed.v1`.
- On a conflict or a failed check, send a fix worker at once. Do not wait for me. Swap the
  label back to a `step:` label, usually `step: fixing review`.
- When the fix is done, swap to `ready for review` and ask me to review again.
- After you handle an exit, start the poll again.
