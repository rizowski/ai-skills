# Worker pane, PR status line and review pane

Three optional parts of the orchestrator mod. All are off by default. Turn each on or off in the plugin options (the `/config` menu, or `pluginConfigs` in settings under `orchestrator`). A change reloads the mod.

## Worker pane

Option `workerPane` (boolean, default off). When on, a pane titled Workers opens at session start, and the `/orchestrator-workers` command opens it again.

It lists the session's subagents that are running, plus the ones that finished in the last hour. Each line shows the type, the model, the state, the tool-use count and the run time. The mod forgets the tool count and end time of an agent that finished more than an hour ago. A line starts with `!` and turns to the warning color when the tool count is over the threshold. The threshold is the option `toolThreshold` (number, default 60, the slice rule).

What the mod API gives, and what it does not:

- The API gives the type, the model, the state and the start time. It gives no end time and no tool-use count.
- The mod counts the `tool.call` events of each subagent itself. A count starts when the mod loads, so a subagent that ran before a reload shows a low count.
- The mod takes the end time as the moment it first sees the subagent finished. For one that was already finished at load, it uses the start time, so that agent may drop out of the list early.
- The pane redraws every 5 seconds.

## PR status line

Option `prStatusLine` (boolean, default off). When on, the status line shows the PR of the current branch, for example `PR #12 open · checks pass · approved`. The state is `draft`, `open`, `merged` or `closed`. A merged PR shows no checks or review. When the branch has no PR, or `gh` fails, the status line is cleared and shows nothing.

How it refreshes:

- Every 60 seconds, and once at session start.
- After a Bash command of the main session that runs `git` or `gh` finishes, at most once per 60 seconds. A subagent's command never refreshes it.
- One read runs at a time. A request during a read asks for one more read after it.

The mod reads the branch checked out in the session's current folder, finds the PR number with `gh pr view <branch>`, then runs `python3 -I scripts/pr_watch.py --snapshot <number>`. The rules for the state, the check rollup and the review state live only in `pr_watch.py`. The mod only words one line of its output.

## Ready for review pane

Option `reviewPane` (boolean, default off). When on, a pane titled Ready for review opens at session start, and the `/orchestrator-review` command opens it again. Option `reviewLabel` (string, default `ready for review`) names the PR label that marks a PR as waiting for you.

The pane lists the open PRs of the repository of the session's folder that carry the label. Drafts are skipped. The newest PR is first. Each line is `#<number> <title>` and nothing else. The whole line is a link to the PR. On the terminal it is an OSC 8 hyperlink, and the desktop app draws an anchor. A title that is longer than the pane is cut with an ellipsis.

What the pane shows when something is off:

- With no PR, it shows `Nothing waits for your review.`
- When `gh` fails, it shows `Could not read pull requests.` and keeps the last good list below it.

How it refreshes: the same way as the PR status line. Every 60 seconds, once at session start, and after a Bash command of the main session that runs `git` or `gh`, at most once per 60 seconds. One read runs at a time. The read is one call: `gh pr list --label <label> --state open --json number,title,url,isDraft`.

## Tests

`claude plugin test plugins/orchestrator` runs `hooks/workers.test.tsx`, `hooks/prstatus.test.tsx` and `hooks/review.test.tsx` with the other mod tests.
