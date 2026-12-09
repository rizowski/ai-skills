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

## 3. Report check (PostToolUse on Agent), key `report_check`

When a finished agent changed code (worktree isolation, a worktree path in the report, or a named commit), and the report has no line that names a check with its exit code, it adds a reminder to the orchestrator context. It adds the same kind of reminder when the report claims a `/code-review` ran, because only the orchestrator runs it. It adds context only; it never blocks.

A background start returns at once with no report, so this hook does not see that report when it arrives later as a task notice. Check those reports by hand.

## Tests

`cd plugins/orchestrator/hooks && python3 -m unittest`
