# Orchestrator hooks

Six command hooks guard an orchestrator session. They live in the plugin's `hooks/` folder and are wired in `hooks/hooks.json`. They are Python 3 scripts that read the hook JSON from stdin. An error makes a hook exit 0 without blocking, so a hook bug never stops work. Each command also exits 0 when its script file is gone, for example after a plugin update.

## Scope: the session marker

The hooks do nothing in a session that is not running the orchestrator. At launch, `scripts/sweep.sh --orchestrator` writes a marker file `~/.claude/orchestrator-state/sessions/<session_id>`. Without the `--orchestrator` flag `sweep.sh` never writes a marker (it prints `hooks: not marked`), so a plain digest run in another session does not turn the hooks on. `sweep.sh --hooks-off` removes the marker of the current session. The id is `CLAUDE_CODE_SESSION_ID` from the harness. When it is not set, `sweep.sh --orchestrator` writes no marker and prints `hooks: off (no session id)`; it never guesses the session from the newest transcript, because that could be another session. Every hook checks the marker first and exits 0 silently when it is missing. Each hook run refreshes the marker's modification time, so a long session does not expire; `sweep.sh` deletes only markers untouched for 7 days.

Set `ORCHESTRATOR_STATE_DIR` to use another state folder. One module, `scripts/orch_state.py`, knows the folder; the hooks, the scripts and `sweep.sh` all use it.

## Config

`~/.claude/orchestrator-state/config.json`, all keys optional:

```json
{
  "agent_guard": true,
  "question_ledger": true,
  "due_gate": true,
  "reask_hours": 4,
  "watchdog": true,
  "report_check": true,
  "worker_limits": true,
  "worker_max_calls": 60,
  "worker_max_minutes": 45,
  "worker_grace": 10,
  "worker_hard_stop": true,
  "writing_agents": ["orchestrator:worker", "general-purpose"],
  "sweep_ignored_ok": ["node_modules", ".pnpm-store", "dist", "build", "out", "coverage", ".turbo", ".moon/cache", ".next", ".astro", "__pycache__", ".pytest_cache", "*.log", ".DS_Store"]
}
```

These are the defaults. Set a hook key to `false` to turn that hook off. `reask_hours` is a positive number. Delete a session marker to turn all of them off for one session.

## 1. Agent guard (PreToolUse on Agent), key `agent_guard`

It denies an agent start that breaks a rule. One deny text names every problem of that start, each with its fix. It denies when:

- `subagent_type` is `fork`
- the prompt has no `Role: <name>` line in its first 5 lines, names a role that the settings do not have, or has two different `Role:` lines
- `model` is missing, or is not the model of that role. A full model id in the settings, such as `claude-opus-5-6`, matches the alias of its family (`opus`). So another model needs another role, for example `Role: escalation`
- the settings hand the role off, and the first 5 lines have no `Handoff failed: <reason>` line. With that line, the agent starts on the fallback model
- `model` is the name of the handoff worker
- the main session starts an agent type of `writing_agents` and `isolation` is not `worktree`. A prompt that starts with "Read-only" or "Change nothing" is exempt. The `Role:`, `Handoff failed:` and blank lines before it do not count
- the model settings file is broken. The reason names the file and the problem

A start by a subagent needs no `Role:` line, because skills such as `/code-review` start their own agents there. If its `Role:` line names a known role, the rules above apply. Any other such line is ignored. The `worktree` rule never applies to it, because a helper of `/simplify` or `/code-review` must see the tree of the worker that started it. With a broken settings file, only the `fork` rule applies to it.

It never blocks another tool.

## 2. Question ledger (PreToolUse, PostToolUse and PostToolUseFailure on AskUserQuestion), key `question_ledger`

It saves each question as open before the dialog shows, and resolves it when the user answers. A question that times out, or whose session ends, stays open. For such a question the hook tells the session its id and not to assume the answer.

An answer is also kept as a decision, which `ledger.py find` searches. When a question is asked again with the same wording, the answer "work on it", "file it" or "drop it" sets the status `working`, `filed` or `dropped`. It has to be the whole answer. Case, outer spaces and a final period do not count. If the question had that phrase as one of its options when it was first asked, the answer is an ordinary one; "(Recommended)" after the phrase does not count. For a question that was saved without options (`ledger.py add question`), only "drop it" sets a status. Every other answer sets `answered`. A question in any other wording makes a second item.

An open request is asked again in the same way: a question with its saved wording updates the request and makes no second item. An answer that starts with "work on it", "file it" or "drop it" sets its status too. With any other answer, the request stays open and the answer is saved on it, because only those three settle a request. The hook tells the session to act on the answer and then to resolve the request with `ledger.py resolve`.

The hook adds only questions. A request of the user that is not finished goes in with `ledger.py add request`, and the watchdog adds the landings.

## 3. Due gate (Stop), key `due_gate`

It blocks the end of a turn in two cases, once for each stop:

- An open question, request or landing was last asked `reask_hours` ago or more (default 4). The block lists the items and counts as asking, so the next one comes `reask_hours` later. A question is listed with its options, to offer again plus "Drop it", at most 4 in all. A request gets the three choices. A landing that waits for a step of the user can stay open, and it is listed again after `reask_hours`, not at each stop.
- The reply asks the user to merge or review a PR that is still a draft, or calls it ready. It looks at the first 10 PRs of the reply, with one `gh pr view` each, and a block names the PRs that it did not check. When `gh` fails, it does not block.

## 4. Watchdog (Stop, `asyncRewake`), key `watchdog`

`hooks/watchdog.py` starts in the background after a stop. One runs for each session, and it polls GitHub every 60 seconds with one search for the open PRs of the current user in this repo. It replaces its own process every 30 minutes and ends when Claude ends or the marker is removed. It runs only when the URL of the `origin` remote contains `github.com`. An ssh host alias such as `github.com-work` counts, but GitHub Enterprise is not covered.

On each poll it takes a draft out of draft when its blocker is `ready`, and sets the label `ready for review`. It never merges. It wakes the session for:

- a PR that became ready to merge, with its risk
- a PR out of draft that is ready to merge again, once after each repair of a problem that a poll saw. The problem is a conflict, a failed check, a missing review, a hold or a reported stall. One that came and went between two polls is no news. Checks that only run again after a push are no news. The label goes back to `ready for review`
- a merge, which also opens a landing in the ledger, or a close without a merge. For a PR that the session never saw in its search, this can come up to 30 minutes late
- a failed check or a merge conflict, also on a PR that already has one when the session first sees it. The first poll of a session is the exception: it only records what is there. A conflict that GitHub had not computed at that poll is told as a stall after 1 hour
- a review, a comment or a review thread by someone else
- a PR with the same blocker for 60 minutes. Repeats come after 2 hours, then every 4 hours. A draft that never had a recorded review is reported at most 3 times for the same head in one session, and a new head starts the count again. Two kinds of PR are left out: one held by an open question, because the due gate asks that question again, and one held, directly or through other held PRs, by a PR that is `ready` and out of draft, because that one waits for the user. When the other PR stops being `ready`, the 60 minutes start
- a PR that is `ready` but could not be taken out of draft for 60 minutes
- a PR that someone put back in draft after it was marked ready. It stays a draft, whatever is pushed, until `pr_ready.py reviewed` runs again, and it does not count as stalled
- 10 polls in a row that failed

A wake ends the watchdog, and the next stop starts it again. Shortly before the time limit of the hook, which is one day, it wakes the session for that restart.

At most once an hour for each repo, it also removes agent worktrees that nobody touched for a day (see `references/sweep-and-watch.md`).

## 5. Report check (SubagentStop), key `report_check`

SubagentStop fires when any subagent ends, background ones too, so the check also covers a report that arrives later as a task notice. When a writing subagent changed code and its final message names no check with an exit code, or claims that a `/code-review` ran (in the first person or in a bare past tense, whatever follows: "I ran /code-review and it found no issues", "ran /code-review", "code review: done", "/code-review found nothing"; a negated sentence such as "I did not run /code-review", a plan such as "the orchestrator will run /code-review" or "please run /code-review" passes), the hook blocks once (`decision: "block"`). The subagent then gets a short reason: add the checks with exit codes and drop the review claim, and send its final message again. The exit-code check skips a message under 40 characters; the review-claim check does not. It never blocks when `stop_hook_active` is true.

Both checks run only for a writing agent that changed code; any other subagent is never judged. Changed code is decided from facts, not from text patterns. The `agent_type` must be known and in `writing_agents` (the plugin's scout, `Explore`, `Plan`, `claude-code-guide` and `statusline-setup` are skipped). And the agent's own transcript must show an `Edit`, `Write` or `NotebookEdit` call or a `git commit` command (a read command such as `git show` does not count; or the subagent ran in a worktree under `.claude/worktrees` that holds commits no remote has).

Fields used: `agent_type`, `agent_transcript_path` (the last assistant message, and the message of a `SubagentHandback` call, which carries the report, plus the tool calls as evidence), else `last_assistant_message`, else the hook exits 0; also `stop_hook_active` and `cwd`. The hook never reads `transcript_path`, which is the parent transcript. The `session_id` of a SubagentStop input is the parent session id, so the marker check works; when it does not match, the hook also tries the file name of `transcript_path` (the name only).

There is no PostToolUse copy: SubagentStop covers foreground agents too.

## 6. Worker limits (PostToolUse warning and PreToolUse hard stop), key `worker_limits`

The hook counts the calls of a writing subagent (an `agent_id` in the input and an `agent_type` in `writing_agents`). A plain tool call counts one, and plain calls that run in parallel count one each. A script (`REPL`) counts one: the calls inside it and the first `Poll` after it never count, before and after a limit. The first call starts its clock. The time limit counts from the first tool call of the agent, not from its launch. When the agent has made `worker_max_calls` calls (default 60) or has run `worker_max_minutes` minutes (default 45), the hook adds a message to the tool result: stop new work, commit (a `WIP:` commit if not done), push, write a handoff note (done, left, next step, branch and head) and end. It repeats the message every 5 calls after that, never on each call. The orchestrator then starts a fresh worker from the branch and the note; it never resumes the old one. The PostToolUse part only tells the agent. Workers ignored the warning (three of them ran 102, 128 and 173 calls), so the same script also runs as a PreToolUse hook on every tool (`worker_limits.py --pre`, a hard stop). Once an agent is over its limit, it denies every tool call except the wrap-up and the script tools `REPL` and `Poll`, for `worker_grace` more counted calls (default 10, env `ORCHESTRATOR_WORKER_GRACE`). A script may start so that it can run the wrap-up, and the hook checks each call inside it on its own. While 2 or more calls are left, one script with the commit, the push and the note still works and counts one. Past a limit, if the hard stop lets a plain call through, that call counts. Any other plain call that finishes then was already running, so it does not use up the grace. The wrap-up is: `git add`, `commit`, `push` (never a force push, a delete, `--mirror`, `--prune`, `--receive-pack` or `--exec`, also when abbreviated), `status`, `log` and `diff`; `gh pr` and `gh issue` `comment`, `create`, `edit` and `view`; a tracker comment or update tool (an `mcp__` tool whose own name, after the server name, is `update_task`, `update_issue`, or a comment tool such as `add_issue_comment`, but not `delete_comment`); and `SubagentHandback`. A shell line counts as wrap-up only when every part (split on `;`, `&&` and `||`) is one of these. A pipe, a redirect, `$(...)`, a backtick or a background run makes it a normal command, which is denied. After the grace every call is denied. Only calls that ran are counted, so a denied call never uses up the grace. The deny text says that the limit comes from the user's own settings and lists the wrap-up steps. Set `"worker_hard_stop": false` to keep only the warning.

The environment variables `ORCHESTRATOR_WORKER_MAX_CALLS` and `ORCHESTRATOR_WORKER_MAX_MINUTES` win over the config keys, which win over the defaults. A value that is not a positive number is ignored. The main thread, read-only agents and an agent without a type are never counted. State is `worker_limits.json` in the state folder; an agent idle for a day is dropped. Each call changes the state under an exclusive lock (`worker_limits.json.lock`). Thus parallel calls never lose a count. If the lock is not free within one second, the hook does not count that call. If the state file is broken, the hook starts it fresh. If one entry has the wrong shape, the hook resets only that agent. Each case writes one line to stderr.

## Hook file format

`hooks/hooks.json` holds the `hooks` event map next to a `modules` list (the mod entry point `register.tsx`). The plugin docs document both keys in this one file: the `hooks` key wraps the event map, and a `modules` key in the same file lists a module (Claude Code plugin docs, "Hooks" in the plugin components page and the `hooks` field in the manifest reference). No split into a second file is needed.

## Tests

`cd plugins/orchestrator/hooks && python3 -m unittest`
