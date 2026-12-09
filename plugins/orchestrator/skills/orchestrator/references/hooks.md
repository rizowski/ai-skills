# Orchestrator hooks

Three command hooks guard an orchestrator session. They live in the plugin's `hooks/` folder and are wired in `hooks/hooks.json`. They are Python 3 scripts that read the hook JSON from stdin. Any error or timeout makes a hook exit 0 and print nothing, so a hook bug never blocks work.

## Scope: the session marker

The hooks do nothing in a session that is not running the orchestrator. At launch, `scripts/sweep.sh` writes a marker file `~/.claude/orchestrator-state/sessions/<session_id>`. The id is `CLAUDE_CODE_SESSION_ID`; when that is not set, it is the newest transcript of the project, as `spend.py` finds it. Each run of `sweep.sh` refreshes the marker and deletes markers older than 7 days. Every hook checks the marker first and exits 0 silently when it is missing or older than 7 days.

Set `ORCHESTRATOR_STATE_DIR` to use another state folder.

## Config

`~/.claude/orchestrator-state/config.json`, all keys optional:

```json
{
  "agent_guard": true,
  "stop_watch": true,
  "report_check": true,
  "writing_agents": ["orchestrator:worker", "general-purpose"]
}
```

Set a hook key to `false` to turn that hook off. Delete a session marker to turn all three off for one session.

## 1. Agent guard (PreToolUse on Agent), key `agent_guard`

It denies an agent start, with a short reason, when:

- `subagent_type` is `fork`
- `model` is missing and the agent type does not pin a model in its definition (the plugin's `agents/*.md` frontmatter; any other type needs an explicit model)
- the agent type is in `writing_agents` and `isolation` is not `worktree`. A start that runs in the background and whose prompt contains "Read-only" or "Change nothing" is exempt from this rule.

It never blocks another tool.

## 2. Stop watch (Stop), key `stop_watch`

When the orchestrator is about to stop, it runs `pr_watch.py --snapshot` and `worktree_sweep.py --quiet --no-fetch`. If an open PR of the user has a failed check or a merge conflict, or a worktree is removable, it blocks once with a compact list. It never runs:

- when `stop_hook_active` is true
- more than once per 10 minutes per session
- twice with the same content (a hash is kept in `stop_watch.json` in the state folder)

Its runtime is capped at about 12 seconds.

## 3. Report check (SubagentStop), key `report_check`

SubagentStop fires when any subagent ends, background ones too, so the check also covers a report that arrives later as a task notice. When the subagent changed code and its final message names no check with an exit code, or claims that a `/code-review` ran, the hook blocks once (`decision: "block"`). The subagent then gets a short reason: add the checks with exit codes and drop the review claim, and send its final message again. It never blocks when `stop_hook_active` is true.

Changed code means: the final message names a commit or a worktree path, or the subagent ran in a worktree under `.claude/worktrees` that holds commits no remote has.

Fields used: `last_assistant_message`, `agent_transcript_path` (the last assistant message, and the message of a `SubagentHandback` call, which carries the report), `stop_hook_active`, `cwd`. The `session_id` of a SubagentStop input is the parent session id, so the marker check works; when it does not match, the hook also tries the file name of `transcript_path`, which is the parent transcript.

There is no PostToolUse copy: SubagentStop covers foreground agents too.

## Hook file format

`hooks/hooks.json` holds the `hooks` event map next to a `modules` list (the mod entry point `register.tsx`). The plugin docs document both keys in this one file: the `hooks` key wraps the event map, and a `modules` key in the same file lists a module (Claude Code plugin docs, "Hooks" in the plugin components page and the `hooks` field in the manifest reference). No split into a second file is needed.

## Tests

`cd plugins/orchestrator/hooks && python3 -m unittest`
