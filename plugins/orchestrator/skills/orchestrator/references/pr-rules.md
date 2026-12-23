# PR rules: evidence, labels, blockers

Read this before the first PR of a session. A worker on a visible change reads "Evidence".

## Evidence

A PR that changes something visible shows it before and after, in the PR body. The files are
never committed on the PR branch and never appear in the PR diff.

What to capture:

- Prefer a video over screenshots, so that motion and behavior are visible. Use the Claude in
  Chrome `gif_creator` tool, the chrome-devtools `screencast_start` and `screencast_stop`
  tools, or the recorder of a simulator or emulator. Start before the action and stop after
  the end state settles. A screenshot is fine for a static state, or when no recorder is
  available. Then say why in the PR.
- Show the same screen and state before and after. Take the before from `origin/main` and the
  after from the branch. For a new screen, say that there is no before.
- Capture the real thing: the app in a simulator or emulator, the page in a browser, or the
  real UI components rendered (Compose screenshot or preview tests, Playwright, Storybook).
  Mocked data is fine. A drawn mockup is not evidence.

How to attach it. `gh` cannot upload images or video, so each PR gets its own orphan branch,
`pr-evidence-<pr number>`:

1. Open the draft PR first, to get its number. Under one PR per feature, only the worker of the
   last task opens it, so that worker captures the evidence for the whole feature.
2. Make a second worktree outside the repo with
   `git worktree add --detach ../<repo>-evidence-<pr>`. In it, run
   `git switch --orphan pr-evidence-<pr>`.
3. Copy the files in, commit them, and run `git push origin pr-evidence-<pr>`.
4. Embed each image in the PR body as
   `![name](https://github.com/<owner>/<repo>/blob/pr-evidence-<pr>/<file>?raw=true)`.
   This form also works in a private repo. An image is never a link. A video is a link,
   `[name](same URL)`, under its poster image.
5. Use a two-column table with before on the left, and one row for each screen and state. Name
   the method that captured it.
6. Remove the evidence worktree. Leave the branch on the remote.

The report gives the path of each file and describes what it shows: motion, timing, flicker
and the end state.

The orchestrator makes sure of three things before it records the review:
`gh pr diff <n> --name-only` lists no image or video, the PR body embeds the before and the
after, and the worker described both. It does not open the files. If one is missing, the work
goes back to a worker.

## Labels

An open PR that an agent still works on carries exactly one `step:` label. Change it at each
transition with `gh pr edit <n> --remove-label "<old>" --add-label "<new>"`. A PR out of draft
gets one only while it has a blocker. For a small fix without a blocker, such as an answer to a
comment, it keeps `ready for review`, because nothing would set that label back. The labels:

- `step: building`
- `step: code review`
- `step: fixing review`
- `step: design pass`
- `step: waiting on merge order`

`pr_ready.py` sets two labels itself. A promotion replaces the `step:` label with
`ready for review`, and so does a repair: when a PR out of draft was blocked and is `ready`
again, the watchdog sets that label back and wakes you once. `rework` sets
`step: fixing review`. The repo must have both labels. If
`ready for review` is missing, the PR still leaves draft. The label is tried 10 times, once at
each poll, and then you set it yourself. The wake that says the PR is ready also says that the
label could not be set; nothing is said after the last try. If `rework` says that the labels were not changed,
run it again. Create a missing label with `gh label create "<name>"`.

## Blockers

`python3 -I "<scripts>/pr_ready.py" status` prints one line for each of my open PRs, with the
one thing that blocks it and for how long. The first that applies wins:

| Blocker | What to do |
|---|---|
| `conflict` | A `fix` agent merges the base branch. |
| `checks failing` | A `fix` agent repairs the check. |
| `put back in draft` | Nothing. I put it back after it was marked ready. When I want it finished, do the work and record a review again. |
| `needs review` | Review the PR, or record a review that is done. |
| `held by #N` | Finish that PR. The hold clears when it merges or closes. |
| `held by question Q-N` | Get the answer. The hold clears when the question is answered, done or dropped. If I only say "work on it" or "file it", the PR stays held: settle the question with `ledger.py resolve <Q-ID> done --answer "..."`, or run `pr_ready.py hold <n> --after none`. |
| `checks running` | Nothing. A new head also waits here for 120 seconds, so that CI can register its checks. |
| `ready` | If it is still a draft, the watchdog marks it ready at its next poll. |

- A reviewer checks out with `gh pr checkout <n> --detach`. Without `--detach`, git refuses while the
  worker's tree still holds the branch.
- `reviewed <n> --head <sha>` takes a pushed commit of the PR. It refuses one of the base branch.
- The review stands while the later commits change fewer than 150 lines in total. Commits that
  are already on the base branch, generated files, lock files, snapshots and `*.md` do not
  count. After a rebase, it stands if the whole diff of the PR is the same. This count needs
  git 2.41 or newer. With an older git, a later commit that changes code sets the PR back to
  `needs review`.
- The review of a commit whose content is already on the base branch, as after a squash merge,
  covers no later commit. If main later changed the same lines, this is not detected, and the old
  review can still cover a small follow-up.
- `hold <n> --after <PR>` refuses a number that is not a PR. If GitHub cannot be asked, the hold
  is set, with a warning.
- `rework <n>` clears the review and puts the PR back in draft.
- `gh pr ready` cannot name a commit, so a push in the same second can slip into the
  promotion. The next poll judges the new head.
- If I put a promoted PR back in draft, it stays there, whatever is pushed, until `reviewed` runs
  again. GitHub can answer late, so this blocker shows only 120 seconds after the promotion.
