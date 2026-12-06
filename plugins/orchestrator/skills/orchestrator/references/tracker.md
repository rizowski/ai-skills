# The tracker of a project

Read this at launch. Also read it before the first task you add, move or close in a session.

## Where the setting is

The file `.claude/orchestrator-tasks.json` at the repository root names the tracker. Outside
a repository, the file is in the session's folder. The tasks pane reads the same file, so
the pane and you always use the same tracker.

```json
{
  "sources": [
    { "type": "mcp", "server": "kanzo", "tool": "list_tasks", "args": { "project": "home" } },
    { "type": "markdown", "path": "TASKS.md" }
  ]
}
```

- `sources` is an ordered list. You write tasks to the first source. The pane shows the
  first source that answers.
- With no file, the tracker is the checklist file `TASKS.md` at the repository root. But
  first look for a tracker that the project names somewhere else: the `Tracker:` line of
  the priorities file, the repository's `CLAUDE.md`, or a Kanzo project linked to the
  repository (`list_projects`). If you find one, ask me once whether to use it, and write
  the answer into the file. Then the pane shows the same tracker.
- If the first source does not answer, tell me. Do not write the task to the next source,
  because then the tasks split between two trackers.
- A `markdown` source always answers. If its file is missing, the list is empty. So the
  pane never reads a source after it. Put a `markdown` source last.
- If the repository's `CLAUDE.md` names a different tracker than the file, ask me once
  which one is right, and write the answer into the file.

## Source types

| `type` | Fields | How you write a task |
|---|---|---|
| `markdown` | `path` (default `TASKS.md`), `statuses` (optional) | Edit the file. The format is below. |
| `github` | `owner`, `projects`, `statuses` (default `Doing`, `Review`) | `gh issue create`, then `gh project item-add` and `gh project item-edit` for the Status. |
| `mcp` | `server`, `tool`, `args`, `statuses` (optional) | The server's own create and update tools, for example `mcp__kanzo__create_task`. |

The `tool` of an `mcp` source must start with `list`, `get`, `search`, `read` or `find`.
The pane calls it every 2 minutes with no permission prompt, so a write tool is refused.

## The checklist format

```markdown
# Tasks

## Doing
- [ ] [High] Fix the readiness probe on caddy
  - PR #41. Waits on the review.
- [ ] [blocked] [Urgent] Replace the switch in the living room

## Review
- [ ] Pull ai-skills main before the next change

## Done
- [x] Remove the Work source from the tasks pane
```

- A heading names the status of the tasks under it. `## Done` and the headings in the
  source's `statuses` work as columns.
- A task is a `- [ ]` item with no indent. `- [x]` is a done task.
- `[Urgent]`, `[High]`, `[Medium]` and `[Low]` set the priority. `[blocked]` marks a task
  that waits on something. Put these tags first, in any order.
- An indented line under a task is its note: the branch, the PR, what is left.
- To move a task, move its line under another heading. To close it, tick the box and move
  it under `## Done`.

Only you, the orchestrator, edit the checklist file, in the root checkout of the
repository. A worker runs in its own worktree. Its edit of the file lands in its PR, not in
the copy that the pane reads. Tell each worker not to edit the file. Update the file from
the worker's report.

If the repository's rules allow it, commit the file with your other tracker changes. If
they do not, add the file to `.git/info/exclude` and tell me once.
