# issue-planning

Plan a feature or write a bug report, and file it as a GitHub issue. The skills ask about every unclear point, link related issues, and file only after you approve.

## What it ships

| Part | Name | What it does |
|---|---|---|
| Skill | `/feature-planning <idea>` | Designs and plans a feature, asks about every unclear point, and files the approved plan as an issue. For a visible change, it makes a design artifact. |
| Skill | `/bug-report <what went wrong>` | Writes a bug report with the steps, the expected and actual results, the environment and the severity, and files it the same way. It does not fix the bug. |
| Agent | `issue-planning:issue-scout` | Read-only search of the repository issues for duplicates and related work. |
| Workflow | `workflows/issue-intake.js` | Runs the issue scout and a code scout side by side. A critic then lists the open questions. It is read-only. |

The shared rules (repository facts, group choice, related issues, issue templates, approval) are in `skills/feature-planning/issue-filing.md`. Both skills follow that file.

## What a repository must provide

The plugin holds no fact about one repository. At run time the skills read these files in the current repository:

1. The work-tracking section of the root `CLAUDE.md`. It must name the tracking doc.
2. The tracking doc (for example `docs/tracking.md`). It gives the facts that the skills need:
   - the owner and the repository name
   - the groups (for a repository that has them): a table of path prefix, group label and GitHub Project title
   - the labels (type, severity, design and so on), and the Status values of the Projects
   - the `gh` commands to file, read and update issues
   - the issue templates and the style rules (a repository can set its own)
3. A layout doc (for example `docs/layout.md`). It is optional. The skills use it to find the folders that a request touches.

If a repository has no tracking doc, the skill asks the user once for the owner, the Projects and the labels. It then offers to write a tracking doc in this format. The skills never create a Project or a label.

## Token scopes

`gh project list` and any Project read or write need the `read:project` scope (and `project` to write). If `gh` reports "missing required scopes", run:

```text
gh auth refresh -s read:project,project
```

The issue scout does not read Projects, so the issue search works without these scopes.

## Hindsight (optional)

The Hindsight steps need the `mcp__hindsight__*` tools. They search the project memory before they ask questions, and they record a filed feature as an initiative. If the tools are missing, the skills skip these steps without an error.

## How the skills run the workflow

This plugin does not rely on a named workflow, `Workflow(name: ...)`. It uses the `scriptPath` form instead. The skill passes the path of the script in its own plugin folder. It finds the folder from `${CLAUDE_PLUGIN_ROOT}`, the way the orchestrator plugin finds its scripts. If that text is not replaced, it uses `${CLAUDE_SKILL_DIR}/../..`.

```
Workflow(scriptPath: "<plugin>/workflows/issue-intake.js", args: { kind, repo, title, summary, group?, paths?, keywords? })
```

Inside the workflow, the agent type is the plugin-namespaced `issue-planning:issue-scout`. The `Workflow` tool accepts `{scriptPath}` in its input and in the `workflow()` call. We did not confirm that a plugin can ship a named workflow. The skills work with `scriptPath` either way. If the workflow cannot run, the skills search by hand.

## Install

```text
/plugin marketplace add rizowski/ai-skills
/plugin install issue-planning@rizo-ai-skills
```

To enable it for every collaborator of a repository, add `"issue-planning@rizo-ai-skills": true` to `enabledPlugins` in the repository `.claude/settings.json`. The marketplace must be known to the user (`extraKnownMarketplaces` in the same file can name it).

## Limits

Each skill asks the model to stay inside a short list of tools, and its frontmatter lists the read `gh` commands as allowed without a prompt. A `gh` write (create, edit, comment, project item) asks for permission, unless your own settings already allow it. `disallowed-tools` removes `Edit` and `NotebookEdit` (and `Write` for `bug-report`) from the pool, but only in the turn that starts the skill; it clears when you send your next message. `feature-planning` allows `Write` and `Skill` only by its prose rules (the design page, in the scratchpad directory), and each use asks for permission, unless your own settings already allow it. Neither skill edits repository files, and neither closes an issue.

The issue scout reads issue text that anyone can write. Claude Code does not accept `Bash(...)` patterns in the `tools:` field of an agent (an entry with a specifier removes the whole tool), so the plugin ships a `PreToolUse` hook (`hooks/hooks.json` and `scripts/scout-guard.py`). For `issue-planning:issue-scout` only, it allows `gh issue list` and `gh issue view` with no shell operator and blocks every other Bash command. The hook needs `python3` on the path.
