# Orchestrator hooks

Four command hooks guard an orchestrator session. They live in the plugin's `hooks/` folder and are wired in `hooks/hooks.json`. They are Python 3 scripts that read the hook JSON from stdin. Any error or timeout makes a hook exit 0 and print nothing, so a hook bug never blocks work.

## Scope: the session marker

The hooks do nothing in a session that is not running the orchestrator. At launch, `scripts/sweep.sh --orchestrator` writes a marker file `~/.claude/orchestrator-state/sessions/<session_id>`. Without the `--orchestrator` flag `sweep.sh` never writes a marker (it prints `hooks: not marked`), so a plain digest run in another session does not turn the hooks on. `sweep.sh --hooks-off` removes the marker of the current session. The id is `CLAUDE_CODE_SESSION_ID` from the harness. When it is not set, `sweep.sh --orchestrator` writes no marker and prints `hooks: off (no session id)`; it never guesses the session from the newest transcript, because that could be another session. Every hook checks the marker first and exits 0 silently when it is missing. Each hook run refreshes the marker's modification time, so a long session does not expire; `sweep.sh` deletes only markers untouched for 7 days.

Set `ORCHESTRATOR_STATE_DIR` to use another state folder. One module, `scripts/orch_state.py`, knows the folder; the hooks, the scripts and `sweep.sh` all use it.

## Config

`~/.claude/orchestrator-state/config.json`, all keys optional:

```json
{
  "agent_guard": true,
  "stop_watch": true,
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

Set a hook key to `false` to turn that hook off. Delete a session marker to turn all of them off for one session.

## 1. Agent guard (PreToolUse on Agent), key `agent_guard`

It denies an agent start, with a short reason, when the model settings file is broken (the reason names the file and the problem; see "Model settings" in the skill), or when:

- `subagent_type` is `fork`
- `model` is missing and the agent type is a built-in type (`general-purpose`, `Explore`, `Plan`) or a defined type whose definition sets no model or `model: inherit`. An agent whose definition sets a model counts as pinned: this plugin's agents, the project's `.claude/agents/*.md` (read from the session `cwd`), `~/.claude/agents/*.md` and the newest installed version of every other plugin (`~/.claude/plugins/cache/*/*/<version>/agents`). A type with no known definition is allowed. The plugin prefix of an agent name is the `name` in `.claude-plugin/plugin.json`, not the folder name (the cache folder is a version number)
- the agent type is in `writing_agents` and `isolation` is not `worktree`. A start whose prompt contains "Read-only" or "Change nothing" is exempt from this rule, in the foreground or the background.

It never blocks another tool.

## 2. Stop watch (Stop), key `stop_watch`

When the orchestrator is about to stop, it runs `pr_watch.py --snapshot` and `worktree_sweep.py --quiet --no-fetch`. If an open PR of the user has a failed check or a merge conflict, or a worktree is removable, it blocks once with a compact list. It never runs:

- when `stop_hook_active` is true
- more than once per 10 minutes per session
- twice with the same content (a hash is kept in `stop_watch.json` in the state folder). An empty list clears the hash, so a problem that goes away and comes back alerts again

Its runtime is capped at about 12 seconds. The state file is written atomically (temp file, then rename) and sessions older than 7 days are dropped. A script that fails or times out adds nothing; the hash of the partial content is stored, so the same partial alert never repeats, and a fuller list later alerts again. The reason names the full path of the script to run, for example `python3 -I <plugin root>/scripts/worktree_sweep.py --apply`.

## 3. Report check (SubagentStop), key `report_check`

SubagentStop fires when any subagent ends, background ones too, so the check also covers a report that arrives later as a task notice. When a writing subagent changed code and its final message names no check with an exit code, or claims that a `/code-review` ran (in the first person or in a bare past tense, whatever follows: "I ran /code-review and it found no issues", "ran /code-review", "code review: done", "/code-review found nothing"; a negated sentence such as "I did not run /code-review", a plan such as "the orchestrator will run /code-review" or "please run /code-review" passes), the hook blocks once (`decision: "block"`). The subagent then gets a short reason: add the checks with exit codes and drop the review claim, and send its final message again. The exit-code check skips a message under 40 characters; the review-claim check does not. It never blocks when `stop_hook_active` is true.

Both checks run only for a writing agent that changed code; any other subagent is never judged. Changed code is decided from facts, not from text patterns. The `agent_type` must be known and in `writing_agents` (the plugin's scout, `Explore`, `Plan`, `claude-code-guide` and `statusline-setup` are skipped). And the agent's own transcript must show an `Edit`, `Write` or `NotebookEdit` call or a `git commit` command (a read command such as `git show` does not count; or the subagent ran in a worktree under `.claude/worktrees` that holds commits no remote has).

Fields used: `agent_type`, `agent_transcript_path` (the last assistant message, and the message of a `SubagentHandback` call, which carries the report, plus the tool calls as evidence), else `last_assistant_message`, else the hook exits 0; also `stop_hook_active` and `cwd`. The hook never reads `transcript_path`, which is the parent transcript. The `session_id` of a SubagentStop input is the parent session id, so the marker check works; when it does not match, the hook also tries the file name of `transcript_path` (the name only).

There is no PostToolUse copy: SubagentStop covers foreground agents too.

## 4. Worker limits (PostToolUse warning and PreToolUse hard stop), key `worker_limits`

Every tool call of a writing subagent (an `agent_id` in the input and an `agent_type` in `writing_agents`) counts for that agent. The first call starts its clock. The time limit counts from the first tool call of the agent, not from its launch. When the agent has made `worker_max_calls` calls (default 60) or has run `worker_max_minutes` minutes (default 45), the hook adds a message to the tool result: stop new work, commit (a `WIP:` commit if not done), push, write a handoff note (done, left, next step, branch and head) and end. It repeats the message every 5 calls after that, never on each call. The orchestrator then starts a fresh worker from the branch and the note; it never resumes the old one. The PostToolUse part only tells the agent. Workers ignored the warning (three of them ran 102, 128 and 173 calls), so the same script also runs as a PreToolUse hook on every tool (`worker_limits.py --pre`, a hard stop). Once an agent is over its limit, it denies every tool call except the wrap-up, for `worker_grace` more calls (default 10, env `ORCHESTRATOR_WORKER_GRACE`). The wrap-up is: `git add`, `commit`, `push` (never a force push, a delete, `--mirror`, `--prune`, `--receive-pack` or `--exec`, also when abbreviated), `status`, `log` and `diff`; `gh pr` and `gh issue` `comment`, `create`, `edit` and `view`; a tracker comment or update tool (an `mcp__` tool whose own name, after the server name, is `update_task`, `update_issue`, or a comment tool such as `add_issue_comment`, but not `delete_comment`); and `SubagentHandback`. A shell line counts as wrap-up only when every part (split on `;`, `&&` and `||`) is one of these. A pipe, a redirect, `$(...)`, a backtick or a background run makes it a normal command, which is denied. After the grace every call is denied. Only calls that ran are counted, so a denied call never uses up the grace. The deny text says that the limit comes from the user's own settings and lists the wrap-up steps. Set `"worker_hard_stop": false` to keep only the warning.

The environment variables `ORCHESTRATOR_WORKER_MAX_CALLS` and `ORCHESTRATOR_WORKER_MAX_MINUTES` win over the config keys, which win over the defaults. A value that is not a positive number is ignored. The main thread, read-only agents and an agent without a type are never counted. State is `worker_limits.json` in the state folder; an agent idle for a day is dropped. Each call changes the state under an exclusive lock (`worker_limits.json.lock`). Thus parallel calls never lose a count. If the lock is not free within one second, the hook does not count that call. If the state file is broken, the hook starts it fresh. If one entry has the wrong shape, the hook resets only that agent. Each case writes one line to stderr.

## Hook file format

`hooks/hooks.json` holds the `hooks` event map next to a `modules` list (the mod entry point `register.tsx`). The plugin docs document both keys in this one file: the `hooks` key wraps the event map, and a `modules` key in the same file lists a module (Claude Code plugin docs, "Hooks" in the plugin components page and the `hooks` field in the manifest reference). No split into a second file is needed.

## Tests

`cd plugins/orchestrator/hooks && python3 -m unittest`
