# ai-skills

My skills for AI coding agents, packaged as a Claude Code plugin marketplace.

| Plugin | What it does |
|---|---|
| [orchestrator](plugins/orchestrator/skills/orchestrator/SKILL.md) | Runs a Claude Code session as an orchestrator: it manages worker subagents against a priorities file, does no task work itself, and shows current work, pull requests ready to merge and questions in a pane. |
| [keep-promise](plugins/orchestrator/skills/keep-promise/SKILL.md) | `/keep-promise`: give it a business promise and a challenge to break it. It reads the code, proves step by step that the promise holds, or documents the exact input that breaks it. The analysis is read only. For a break it commits failing tests first, opens a draft PR, then asks before it fixes. |
| [issue-planning](plugins/issue-planning/README.md) | `/feature-planning` and `/bug-report`: plan a feature or write a bug report, ask about every unclear point, and file it as a GitHub issue. It reads the repo's own tracking doc. |

## Agents

The plugin ships two lean subagent types. They start with far less context than `general-purpose`, which keeps long orchestrator sessions cheaper.

| Agent | Model | Use it for |
|---|---|---|
| `orchestrator:scout` | haiku | Read-only lookups in a repo or on GitHub. No project instructions, no MCP tools, no edits. |
| `orchestrator:worker` | sonnet | A code task driven to an open draft PR. Keeps the repo's instructions. No MCP tools. |

Use `general-purpose` or a project specialist when a task needs MCP tools (cloud accounts, trackers, browsers). In an orchestrator session, each prompt names a role, and the settings give the model of that role (see "Model settings").

A worker is done when its work is committed, the checks pass by exit code, its feature branch is pushed with a draft pull request open, the tracker task has a comment, and its report lists the user's steps with exact commands. Workers never push to the default branch, merge a pull request or force push. A separate agent reviews the pull request, because a worker's own `/code-review` forks and returns too late.

## How a pull request reaches you

The orchestrator names a pull request to you only when it is ready to merge.

1. A worker opens a draft.
2. One agent reviews the whole pull request, and a fix agent clears the findings. The orchestrator then records the review with `pr_ready.py reviewed`.
3. The watchdog, a hook that runs in the background after each stop, polls GitHub every minute. It takes the draft out of draft when it has no conflict, its checks pass, the review covers the head commit and nothing holds it.
4. You merge. The plugin never merges, deploys or force pushes. After the merge, the orchestrator follows the deploy and closes the task without asking.

Later commits need no new review while they change fewer than 150 lines in total. Generated files, lock files, snapshots, `*.md` files and commits from the base branch do not count. This count needs git 2.40 or newer. With an older git, a later commit that changes code needs a new recorded review.

Each repository needs the labels `ready for review` and `step: fixing review`. Without the first one, a pull request still leaves draft, and the watchdog tries the label again at each poll:

```sh
gh label create "ready for review"
gh label create "step: fixing review"
```

A pull request without a recorded review is never taken out of draft, so your own drafts stay as they are.

The watchdog and the pane read pull requests only when the URL of the `origin` remote contains `github.com`. GitHub Enterprise is not covered.

## Questions that you did not answer

The plugin saves each question that the orchestrator asks, for each repository and across sessions. It also saves requests that were not finished. An open item comes back at the next launch, and after 4 hours in a running session. For each one you choose: work on it, file it, or drop it.

## Model settings

A role names each kind of work, and a settings file gives the model of each role. So you change models without editing the plugin. Files, lowest priority first: the built-in defaults, `~/.claude/orchestrator-settings.json`, then `.claude/orchestrator-settings.json` in the project's main checkout. A key in a later file wins. A missing file means no override. A broken file fails with a message that names the file: for example bad JSON, an unknown key, a role name that differs from another only in case, or a model that is not valid. The defaults:

```json
{
  "models": {
    "lookup": "haiku", "worker": "sonnet", "review": "sonnet", "prReview": "opus", "fix": "sonnet",
    "escalation": "opus", "oneWayDoor": "opus", "fallback": "sonnet",
    "orchestrator": "opus", "advisor": "fable"
  },
  "handoff": { "name": null, "skill": null, "roles": [] }
}
```

- Any other name in `models` is a role of your own.
- `orchestrator` and `advisor` are the models of the main session. A skill cannot set them, so the launch report gives you the `/model` or `/advisor` command when one differs. The advisor is experimental. It is attached only when it ranks at or above the main model.
- `handoff` is optional. It sends a role to another worker first, through a skill. Name the worker and use that name as a model: `"models": { "worker": "athena" }` with `"handoff": { "name": "athena", "skill": "athena-handoff" }`. If the handoff fails, the role runs on the `fallback` model. The other form lists the roles, `"handoff": { "skill": "athena-handoff", "roles": ["worker"] }`, and then the role falls back to its own model.
- `prReview`, `escalation`, `oneWayDoor`, `fallback`, `orchestrator` and `advisor` must be Claude models and cannot be handed off.

A hook denies an agent start of the orchestrator that has no `Role: <name>` line, that uses another model than its role, or that skips the handoff without a `Handoff failed: <reason>` line. `python3 -I plugins/orchestrator/scripts/settings.py` prints the merged settings and the source of each value.

## Scripts

- `settings.py`: prints the merged model settings with the source of each value (default, user or project). Tests: `cd plugins/orchestrator/scripts && python3 -m unittest`.

These are in `plugins/orchestrator/scripts/`. The skill runs them; you can also run them by hand inside a repo.

- `sweep.sh`: one digest of at most about 60 lines. It shows the default branch against `origin`, each worktree (branch, ahead and behind, uncommitted files, lock and whether the lock's process is alive), local branches that `origin` does not have, open pull requests with CI state, the last 5 merged pull requests, open issues by Project Status, the size of the priorities file, the open items of the ledger (with `--orchestrator`), and a `STALLED` list. It needs git and gh, works on macOS bash 3.2, and spends two GitHub API calls. Options: `--no-fetch`, `--no-projects`, `--priorities FILE`, `--orchestrator` (marks the session so the hooks act; the launch command passes it) and `--hooks-off` (removes the mark).
- `ledger.py`: keeps questions, requests, decisions and landings (merged pull requests whose deploy is not confirmed) for each repository. Commands: `add`, `resolve`, `list` and `find`.
- `pr_ready.py`: gives each of your open pull requests one blocker, or `ready`. Commands: `status`, `reviewed`, `hold --after PR|Q-ID|none` and `rework`. `status` changes nothing on GitHub.
- `worktree_sweep.py`: removes finished git worktrees. The default is a dry run; `--apply` removes. A worktree goes only when its PR is merged or closed, it is clean, fully pushed, and no process is inside it. `--idle DAYS` and `--orphans` widen it. `sweep.sh` prints its dry-run count. `--stale DAYS` is a separate mode, and the watchdog runs it with one day. It removes only worktrees named `agent-*` under a `.claude/worktrees` folder, and first keeps unsaved work on a local branch `rescue/<folder>`.
- `pr_watch.py`: one GraphQL call for many PRs. The watchdog uses it for your own open PRs, so you need it only for others. `--snapshot` prints one line per PR; watch mode compares each poll with the one before and exits with a distinct code and a one-line reason on a failed check, a review or comment, a conflict, a merge or a close, a dismissed approval, a draft made ready, a push, or checks turning green. See `references/sweep-and-watch.md`.
- `followups.py`: lists the open PRs and issues that wait with no activity. See `references/sweep-and-watch.md`.
- `orch_state.py`: the one module that knows the state folder, and the shared `gh` helper.
- `spend.py`: estimates cost from Claude Code transcripts. Run it with `python3 -I`. See "Measuring".
- `score.py`: scores each subagent run into a SQLite ledger. See "Scoring workers". `transcripts.py` holds the transcript parsing that `spend.py` and `score.py` share.
- `judge.py`: a small model labels the quality of a sample of runs. See "Judging quality".

## Recommended settings

These are optional. Each name is in the Claude Code docs. Nothing here is changed for you.

- `CLAUDE_CODE_SUBAGENT_MODEL`: environment variable that sets the model for subagents that do not set their own. Set `CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1` as well to force it onto every subagent, which overrides the `model` field of these agents.
- `subagentPromptCacheTtl`: setting, `"5m"` or `"1h"`. It picks how long the prompt cache holds subagent requests. The default for subagents is 5 minutes. Use `"1h"` if you often send follow-ups to a worker after a pause.
- Turn off MCP servers and connectors you do not use. Their tool definitions load into every agent that inherits tools.
- Measure with `/usage` (session cost and cache hit rate) and `/context` (what fills the context window), and with `spend.py` (see "Measuring").

## Measuring

`spend.py` reads the transcripts in `~/.claude/projects/<folder>/` and prints an estimate in weighted units, not dollars. The weights are in the tables at the top of `transcripts.py`. The output holds only numbers, model names, agent types, tool names and 8-character session ids. The `spend_sessions` rows that `--current` records also hold the full session id and the name of the project folder.

```sh
python3 -I plugins/orchestrator/scripts/spend.py --project <repo folder> --days 10
python3 -I plugins/orchestrator/scripts/spend.py --current
python3 -I plugins/orchestrator/scripts/spend.py --trend --weeks 8
```

`--current` shows where the spend of the session that runs it goes (from `CLAUDE_CODE_SESSION_ID`, or the newest session of the project): the starting and current context, tokens and weighted cost by kind (input, cache read, cache write 5m and 1h, output), the cache hit rate, and the advisor and subagent cost. It ends with a one-line `SPEND:` summary and writes one row per session to the `spend_sessions` table of the score.py ledger (`--ledger FILE` to change it). `--trend` prints one line per week from those rows. The orchestrator does not hand off at a context size; a fresh session would re-write its whole starting load to the cache at 1.25x, while a cached read costs 0.1x.

### Scoring workers

`score.py` scores every subagent run from the same transcripts and keeps one row per run in a SQLite file, `~/.claude/orchestrator-ledger/ledger.db` by default. The key is the session id and the agent id, so a second scan adds no duplicate. The rows hold ids, model names, agent types, counts, branch names, PR numbers and times. They hold no transcript text. No command makes a network call.

```sh
python3 -I plugins/orchestrator/scripts/score.py scan --project <repo folder> [--days 14]
python3 -I plugins/orchestrator/scripts/score.py report [--weeks 4]
python3 -I plugins/orchestrator/scripts/score.py pr-cost --repo <owner/name>
```

`stats` prints one JSON object for a date range, for a job that reads it: `python3 -I plugins/orchestrator/scripts/score.py stats --from 2026-11-01 --to 2026-11-28 [--ledger FILE] [--project NAME]`. `--from` is inclusive and `--to` is exclusive, both local dates, compared with the start time of a run. `--project` limits the rows to one project name as stored in the ledger. A missing ledger is an error: exit code 1 and one line on stderr. An empty range gives zero counts and exit code 0. The shape is a contract, and it holds only numbers and names, never text from a transcript:

```json
{
  "schema": 1,
  "from": "2026-11-01",
  "to": "2026-11-28",
  "runs": 123,
  "code_runs": 80,
  "cost": 123456789,
  "failures": {"no_model": {"runs": 10, "cost": 1234}, "over_calls": {"runs": 3, "cost": 5678}},
  "judge": {"off_brief": {"yes": 2, "no": 3, "unknown": 1}},
  "denials": {"git-push": 4}
}
```

`runs` is every run in the range and `code_runs` the code workers among them. `failures` lists every failure kind (also with 0 runs) with the total cost of the runs that have it. `judge` holds each label with its counts, and is `{}` with no judge tables. `denials` is the count per rule, `{}` when there is none. Schema 1: a change to a key or its meaning needs a new schema number.

`scan` without `--days` reads every transcript. `report` lists the failure kinds by total cost, the policy guard denials by rule, the runs and cost by model (with the share of runs that have a failure), the cost per pull request and the top runs. `pr-cost` prints one line per pull request of a repository. `sweep.sh` uses it to print the cost per merged pull request from the ledger, with no GitHub call, and prints "not read" when the ledger is missing. A run can fail in these ways. The limits are constants at the top of `score.py`.

- `no_model`: the Agent call did not set `model`. When the parent transcript does not show the call, `model_set` is NULL and the run is not failed.
- `over_calls`: more than 60 tool calls.
- `gate_gave_up`: the finish gate let the run stop after 3 blocked stops.
- `no_commit` and `no_pr`: a code worker (`orchestrator:worker`, or `general-purpose` with Edit or Write calls) made no successful `git commit`, or no `gh pr create` that printed a pull request URL. Read-only runs are never failed for these.
- `big_context`: peak context above 150,000 tokens.

Policy guard denials are counted in the row and are never a failure. Hook events come from the hook event log (`~/.claude/hook-events/events.jsonl`, or `$CLAUDE_HOOKS_LOG_DIR/events.jsonl`), joined on the session id and the agent id. A run uses only the log when the log holds an event for its session id and agent id, or when it started at or after the first line of the log. Any older run uses only the fixed texts in the transcript (one table in `score.py`). The two are never added. A missing or empty log means the text match for every run, and a broken line is skipped. The ledger keeps denials per rule in the `run_denials` table. A commit counts when its Bash call did not fail and did not report "nothing to commit". Tests: `cd plugins/orchestrator/scripts && python3 -m unittest`.

Baseline before version 2.8.0, from 10 days of real sessions in one project:

| Measure | Value |
|---|---|
| Subagent share of cost | 57% |
| Subagents on `general-purpose` or `Explore` with Opus | 197 of 264 |
| Subagents of type `orchestrator:worker` or `orchestrator:scout` | 12 of 264 |
| Tool calls of the five costliest workers | 354 to 532 each |
| Main-thread cost from turns over 150k tokens of context | 66% |
| Orchestrator context per turn | median 180k, max 347k |
| Context at the first turn | 70k to 80k |
| Main-thread cost from cache misses after idle gaps | 2.6% |

To compare, run the same command on sessions that started after the update, with `--days` set so that only those sessions count. Look for a lower subagent share, more subagents on Sonnet and Haiku, fewer tool calls per subagent, and a lower median context per turn. These are real sessions, not scripted runs, so compare weeks of similar work.

Advisor tokens also show in `/usage`. The transcript records each advisor call as an `advisor_message` entry in `usage.iterations`, with its own model and token counts, outside the top-level usage numbers. `spend.py` counts those entries at the advisor model's weight and shows them as `<model> (advisor)`. If a later Claude Code version stops writing these entries, `spend.py` cannot see the advisor; then trust `/usage`.

### Judging quality

The failure kinds of `score.py` see cost and process. They do not see quality, for example a worker that ignored its brief. `judge.py` covers that gap. Its labels are evidence for a person. A label never blocks anything, and `judge.py` never opens a pull request.

```sh
python3 -I plugins/orchestrator/scripts/judge.py run --project <repo folder> [--weeks 1] [--limit N] [--dry-run]
python3 -I plugins/orchestrator/scripts/judge.py review [--count 5]
python3 -I plugins/orchestrator/scripts/judge.py mark <session id> <agent id> right|wrong
```

`run` picks the 10 costliest runs of code workers, up to 10 more runs with a script failure, and 5 runs with no failure as a control group. The control group is seeded with the ISO week, so a second run picks the same runs. A run that has labels is skipped. For each run it builds a small input: the brief (cut at 6000 characters), the last report (cut at 4000), the files changed by Edit and Write calls with the call count per file, the counts from the ledger, and a summary of the repository rules (the name and description of each skill in `.claude/skills`, and the headings of `CLAUDE.md` in the root and up to two folders down, cut at 3000 characters). The repository folder comes from the `cwd` of the session transcript. When it is not found on this machine, the input says "repository rules: not available" and `ignored_rule` is `unknown`. The summary is never stored. The input says when text was cut. It never holds the whole transcript. One `claude -p` call on `haiku`, with no tools and a temp folder as the working directory, answers six questions with `yes`, `no` or `unknown`: `brief_unclear`, `off_brief`, `unsupported_claim`, `redundant_tests`, `ignored_rule` and `scope_grew`. A call that fails, times out or answers in a wrong shape stores `unknown` for all six. `--dry-run` prints the sample and makes no call and no write.

The ledger holds the answers in `judge_labels` and the verdicts of a person in `judge_checks`. The reason lines go only to `judge-reasons.jsonl` next to the ledger, because a reason can quote the work. `review` prints judged runs with their reasons. `mark` stores your verdict. `score.py report` shows the counts per label and the share of checked runs that you marked right. The only network use is the `claude -p` call.

## Install

This repository is private. Claude Code clones it with the git credentials already on the machine, so sign in first:

```sh
gh auth login
gh auth setup-git
```

Add the marketplace, then install a plugin:

```sh
claude plugin marketplace add rizowski/ai-skills
claude plugin install orchestrator@rizo-ai-skills
```

Inside a session, the same steps are:

```text
/plugin marketplace add rizowski/ai-skills
/plugin install orchestrator --marketplace rizowski/ai-skills
```

If the clone tries SSH and fails, set `CLAUDE_CODE_PLUGIN_PREFER_HTTPS=1`.

Start the skill with `/orchestrator`, or `/orchestrator:orchestrator` if another command uses that name.

## Orchestrator tasks pane

The plugin adds a pane called **Orchestrator tasks**. It has three sections, and it leaves out an empty one:

- `WORKING ON`: the tasks with the status `Doing` or `In progress`, and the agents that are working. An agent stands under the task that its description names, or on its own line.
- `READY TO MERGE`: your open pull requests that are out of draft and have nothing in the way. Each one is a link.
- `QUESTIONS`: the questions that wait for your answer, and below them the questions that you typed in this session.

How it works:

- It opens when a session starts. Run `/orchestrator-tasks` to open it and start a refresh at any time.
- The command was `/orch-tasks` before 3.1.0. It was renamed to `/orchestrator-tasks`, and the old name no longer works.
- It reads everything every 2 minutes, also while the pane is closed. It also reads right after Claude writes to the tracker, a pull request or the ledger:
  - a tool of the `mcp` source's server
  - an edit of the checklist file
  - a `gh` command that changes an issue, a Project item or a pull request
  - a `pr_ready.py` or `ledger.py` command that writes, or an answered question
- The tasks, the pull requests and the questions are read apart from each other. A read of the pull requests stops after 15 seconds, and a call to a tracker after 20 seconds.
- The `github` source shares one read between all sessions. The result is kept for 10 minutes in `~/.claude/dev-mods/orchestrator-tasks-cache/`, and a lock makes one session read while the others wait. A check after a `gh` write reads again only when the shared result is older than 30 seconds.
- After the first full scan, the pane reads only the Projects that held items of this repository. It scans every Project again after 24 hours, and after a `gh` write or `/orchestrator-tasks`.
- After a failed read, no session reads GitHub for 5 minutes, then 10, 20, 40 and at most 60. After a rate limit error, none reads for 30 minutes. When fewer than 300 GraphQL points are left (the `gh api rate_limit` call costs none), none reads until the limit resets. The pane shows the time of the next read.
- If a part cannot be read, the pane shows an error line for it, keeps its last list and tries again. It says `Loading…` until the first reads end.

### Sources

A source is a tracker that the pane reads and the orchestrator writes to. The pane tries the sources of the project in order and shows the `Doing` and `In progress` tasks of the first one that answers. The orchestrator writes tasks to the first source only.

| Source | What it reads | What it needs |
|---|---|---|
| `markdown` | The open `- [ ]` items of a checklist file. The heading above an item is its status. `## Done` is left out. | Nothing. A missing file is an empty list, not an error. |
| `github` | The issues and pull requests of this repository on the owner's GitHub Projects. The `Status` field is the status. | The `gh` CLI, signed in with the `project` scope. |
| `mcp` | The open tasks that a tool of an MCP server lists. The tool can answer JSON (objects with `id` and `title`) or text lines in the form `id [status] title`, as Kanzo does. A line needs an id with a `#number` part, a `[status]`, or both. Text with no such line is an error. | The server, connected in the session. |

A project with no configuration file gets one source: `markdown` with `TASKS.md` at the repository root.

The checklist format is in [`references/tracker.md`](plugins/orchestrator/skills/orchestrator/references/tracker.md). A heading is a status. A task is a `- [ ]` item with no indent. `[Urgent]`, `[High]`, `[Medium]`, `[Low]` and `[blocked]` at the start of a task are tags.

### Configuration per project

To choose the sources of a project, add `.claude/orchestrator-tasks.json` at the root of its repository:

```json
{
  "sources": [
    { "type": "mcp", "server": "kanzo", "tool": "list_tasks", "args": { "project": "home" } },
    { "type": "github", "owner": "my-org", "projects": ["Core", "Shop"], "statuses": ["Doing", "Review"] },
    { "type": "markdown", "path": "TASKS.md" }
  ]
}
```

- `sources`: the sources to try, in order. List one source to turn the fallback off. A `markdown` source always answers, so a source after it is never read.
- `path` (`markdown`): the checklist file, relative to the repository root. The default is `TASKS.md`. An absolute path or a `..` part is an error.
- `owner` (`github`): the user or organization that owns the Projects. The default is the owner of the `origin` remote. Outside a git repository there is no remote, so set it.
- `projects` (`github`): the titles of the Projects to read. The default is every open Project of the owner. A title that does not exist is an error.
- `server` (`mcp`): the server's name as `/mcp` lists it.
- `tool` and `args` (`mcp`): the tool that lists the tasks and its arguments. The tool name must start with `list`, `get`, `search`, `read` or `find`. The pane calls it every 2 minutes with no permission prompt, so a tool that writes or sends is refused.
- `statuses`: the statuses to read. The pane draws only those named `Doing` or `In progress`, in the order given here. For `github` the default is `Doing`, `In progress` and `Review`. Upper and lower case do not matter. For `markdown` and `mcp` the default is every status except a done one (`done`, `closed`, `completed`, `resolved`, `cancelled`).

The `github` source shows only items from the repository of the session. It skips draft items.

If the file has a mistake, the pane shows the mistake and reads no source. It does not fall back to the defaults.

Version 2.0.0 removed the pane because it read only the Work MCP server. Version 2.7.0 brought it back with sources per project. Version 3.0.0 removes the `work` source and adds `markdown` and `mcp`. A configuration file that still names `work` is an error.

### Questions

The `QUESTIONS` section starts with the questions that the orchestrator asked and you did not answer, as `Needs you:` with their age. An unfinished request of yours is there too once it was asked again. Below them are the questions that you typed in this session, with Claude's answers.

- After each prompt that you type, the small fast model labels it `question` or `task`. It also sees the end of the previous reply. A polite request such as "can we add X?" counts as a task. The label runs while the turn runs, so it never delays the prompt. It costs one small model call per prompt. A prompt of 3 words or fewer with no `?` gets no label and no call.
- When a turn that answered a question ends, the question appears, collapsed, with the newest first. If the pane is closed, it opens.
- Press a question to show or hide the answer. Press `✕` on its row to remove it. The pane body scrolls, so a long answer does not hide the other rows.
- Slash commands, `!` shell lines, prompts typed while a turn runs, and prompts from peers, plugins, schedules or notifications are not tracked. An interrupted turn is not tracked.
- The pane keeps the 10 newest questions for the session. An answer over 6,000 characters is cut, and the full answer stays in the transcript.

## Hooks

The hooks act only in a session that `/orchestrator` started. [`references/hooks.md`](plugins/orchestrator/skills/orchestrator/references/hooks.md) describes each one. Settings go in `~/.claude/orchestrator-state/config.json`. New in 4.0.0, with their defaults:

- `question_ledger` (`true`): saves each question and its answer.
- `due_gate` (`true`): blocks the end of a turn while an open item waits longer than `reask_hours`, or when the reply hands over a draft.
- `reask_hours` (`4`): the hours until an open item is asked again.
- `watchdog` (`true`): the pull request watch. It replaces `stop_watch`. The old name still works: `"stop_watch": false` turns the watchdog off.

Version 4.0.0 also removes the "Ready for review" pane with its options `reviewPane` and `reviewLabel`. The section `READY TO MERGE` replaces it.

## Updates

Each plugin sets a `version` in its `plugin.json`. An install stays on its copy until that version changes, so bump it with every release.

- **Automatic:** run `/plugin`, open **Marketplaces**, select `rizo-ai-skills`, and choose **Enable auto-update**.
- **Manual:** `claude plugin marketplace update rizo-ai-skills`, then `claude plugin update orchestrator@rizo-ai-skills`.
- In a running session, apply an update with `/reload-plugins`.

## Add a plugin

1. Create `plugins/<name>/skills/<name>/SKILL.md`.
2. Create `plugins/<name>/.claude-plugin/plugin.json` with `name`, `version` and `description`. Set the version there only, not in `marketplace.json`.
3. Add an entry to `.claude-plugin/marketplace.json` with the same `name` and `"source": "./plugins/<name>"`.
4. Run `claude plugin validate .` before you commit.
