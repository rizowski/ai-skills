# Orchestrator hooks

Three command hooks guard an orchestrator session. They live in the plugin's `hooks/` folder and are wired in `hooks/hooks.json`. They are Python 3 scripts that read the hook JSON from stdin. Any error or timeout makes a hook exit 0 and print nothing, so a hook bug never blocks work.

## Scope: the session marker

The hooks do nothing in a session that is not running the orchestrator. At launch, `scripts/sweep.sh` writes a marker file `~/.claude/orchestrator-state/sessions/<session_id>`. The id is `CLAUDE_CODE_SESSION_ID` from the harness. When it is not set, `sweep.sh` writes no marker and prints `hooks: off (no session id)`; it never guesses the session from the newest transcript, because that could be another session. Every hook checks the marker first and exits 0 silently when it is missing. Each hook run refreshes the marker's modification time, so a long session does not expire; `sweep.sh` deletes only markers untouched for 7 days.

Set `ORCHESTRATOR_STATE_DIR` to use another state folder. One module, `scripts/orch_state.py`, knows the folder; the hooks, the scripts and `sweep.sh` all use it.

## Config

`~/.claude/orchestrator-state/config.json`, all keys optional:

```json
{
  "agent_guard": true,
  "stop_watch": true,
  "report_check": true,
  "writing_agents": ["orchestrator:worker", "general-purpose"],
  "sweep_ignored_ok": ["node_modules", ".pnpm-store", "dist", "build", "out", "coverage", ".turbo", ".moon/cache", ".next", ".astro", "__pycache__", ".pytest_cache", "*.log", ".DS_Store"]
}
```

Set a hook key to `false` to turn that hook off. Delete a session marker to turn all three off for one session.

## 1. Agent guard (PreToolUse on Agent), key `agent_guard`

It denies an agent start, with a short reason, when:

- `subagent_type` is `fork`
- `model` is missing and the agent type does not pin a model in its definition (the plugin's `agents/*.md` frontmatter; `model: inherit` pins nothing; any other type needs an explicit model). The plugin prefix of an agent name is the `name` in `.claude-plugin/plugin.json`, not the folder name (the cache folder is a version number)
- the agent type is in `writing_agents` and `isolation` is not `worktree`. A start that runs in the background and whose prompt contains "Read-only" or "Change nothing" is exempt from this rule.

It never blocks another tool.

## 2. Stop watch (Stop), key `stop_watch`

When the orchestrator is about to stop, it runs `pr_watch.py --snapshot` and `worktree_sweep.py --quiet --no-fetch`. If an open PR of the user has a failed check or a merge conflict, or a worktree is removable, it blocks once with a compact list. It never runs:

- when `stop_hook_active` is true
- more than once per 10 minutes per session
- twice with the same content (a hash is kept in `stop_watch.json` in the state folder)

Its runtime is capped at about 12 seconds. The state file is written atomically (temp file, then rename) and sessions older than 7 days are dropped. A script that fails or times out adds nothing, and the content hash is not recorded as seen, so a timeout never looks like "nothing removable". The reason names the full path of the script to run, for example `python3 -I <plugin root>/scripts/worktree_sweep.py --apply`.

## 3. Report check (SubagentStop), key `report_check`

SubagentStop fires when any subagent ends, background ones too, so the check also covers a report that arrives later as a task notice. When the subagent changed code and its final message names no check with an exit code, or claims that a `/code-review` ran (in the first person and past tense: "I ran /code-review", "ran /code-review", "code review: done"; a plan such as "the orchestrator will run /code-review" or "please run /code-review" passes), the hook blocks once (`decision: "block"`). The subagent then gets a short reason: add the checks with exit codes and drop the review claim, and send its final message again. It never blocks when `stop_hook_active` is true.

Changed code is decided from facts, not from text patterns. The `agent_type` must be able to write: the plugin's scout, `Explore`, `Plan`, `claude-code-guide` and `statusline-setup` are skipped, and so is any known type that is not in `writing_agents`. And the agent's own transcript must show an `Edit`, `Write` or `NotebookEdit` call or a `git commit` command (or the subagent ran in a worktree under `.claude/worktrees` that holds commits no remote has).

Fields used: `agent_type`, `agent_transcript_path` (the last assistant message, and the message of a `SubagentHandback` call, which carries the report, plus the tool calls as evidence), else `last_assistant_message`, else the hook exits 0; also `stop_hook_active` and `cwd`. The hook never reads `transcript_path`, which is the parent transcript. The `session_id` of a SubagentStop input is the parent session id, so the marker check works; when it does not match, the hook also tries the file name of `transcript_path` (the name only).

There is no PostToolUse copy: SubagentStop covers foreground agents too.

## Hook file format

`hooks/hooks.json` holds the `hooks` event map next to a `modules` list (the mod entry point `register.tsx`). The plugin docs document both keys in this one file: the `hooks` key wraps the event map, and a `modules` key in the same file lists a module (Claude Code plugin docs, "Hooks" in the plugin components page and the `hooks` field in the manifest reference). No split into a second file is needed.

## Tests

`cd plugins/orchestrator/hooks && python3 -m unittest`
