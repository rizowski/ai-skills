# Panes and the PR status line

The orchestrator mod draws one pane in every session. A second pane and a status line are off by default. Turn those on or off in the plugin options (the `/config` menu, or `pluginConfigs` in settings under `orchestrator`). A change reloads the mod.

## Orchestrator tasks pane

It opens at session start. `/orchestrator-tasks` opens it again and starts a refresh. It answers at once, and the pane shows the result when the read ends. An empty section is not drawn. The three sections:

- `WORKING ON`: the tasks of the tracker with the status `Doing` or `In progress`. Under a task stand the active agents whose description names it: by its id (`shop#1`, or `#7` for a GitHub task), or by its title for a `TASKS.md` task (at least 3 words). An active agent that names no shown task gets its own line, unless another agent started it.
- `READY TO MERGE`: your open PRs that are out of draft and have the blocker `ready`. Each line links to the PR. A repo has none here when the URL of its `origin` remote does not contain `github.com`, so GitHub Enterprise is not covered.
- `QUESTIONS`: the open questions of the ledger and the requests that were asked again, as `Needs you:` with their age, the oldest first. A request that was only recorded does not show. Below them are the questions that you typed in this session, with Claude's answers.

How it refreshes: every 2 minutes from a timer, also while the pane is closed, and after a write to the tracker, a PR or the ledger. The tasks, the ledger and the PRs are read apart from each other, so a slow one holds back no other. The PR read stops after 15 seconds, and a call to a tracker after 20 seconds. It takes the PR rows that the watchdog saved if they are under 2 minutes old.

A part that cannot be read keeps its last list, and one line at the top says which part failed. The pane says `Loading…` until the first reads end.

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

## Tests

`claude plugin test plugins/orchestrator` runs the `*.test.tsx` files in `hooks/`.
