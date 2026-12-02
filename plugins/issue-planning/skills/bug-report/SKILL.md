---
name: bug-report
description: Turn a fault that the user saw into a clear bug report. Ask for every missing detail, then file it as a GitHub issue with links to related bugs and features. It does not fix the bug. Use when the user says "/bug-report", "report a bug", "file a bug" or "log this bug".
argument-hint: "[what went wrong]"
allowed-tools:
  - ToolSearch
  - AskUserQuestion
  - Read
  - Workflow
  - Bash(gh issue list:*)
  - Bash(gh issue view:*)
  - Bash(gh project list:*)
  - Bash(gh repo view:*)
  - mcp__hindsight__hindsight_search_pages
  - mcp__hindsight__hindsight_read_page
  - mcp__hindsight__hindsight_reflect
disallowed-tools: Edit Write NotebookEdit
---

# Bug report

This skill writes a bug report. It does not fix the bug, and it does not change code.

Plugin folder: `"${CLAUDE_PLUGIN_ROOT}"`, called `<plugin>` below. If that text was not replaced with a path, use `"${CLAUDE_SKILL_DIR}/../.."`, or the newest version under `~/.claude/plugins/cache/rizo-ai-skills/issue-planning/`.

`<plugin>/skills/feature-planning/issue-filing.md` has the shared rules: the repository facts, the group choice, related issues, the bug template and the approval step. Read it before step 1.

## Tools

Use only these tools while this skill runs:

- Bash, only for the `gh` commands that `issue-filing.md` names
- the Hindsight MCP (`mcp__hindsight__*`), to read the project memory, as `issue-filing.md` shows. It is optional.
- AskUserQuestion, for every question to the user
- Read, to read files in this repository and files that the user names, such as a log or a screenshot
- Workflow, only for the `issue-intake` workflow

Do not edit files, run other shell commands, start other agents or use other MCP servers.

These limits last until the bug is filed or the user ends the report, even after the user replies in plain text. Claude Code enforces the frontmatter limits only in the turn that starts the skill. From the second turn on, only these rules hold. Ask with AskUserQuestion where you can, because its answers stay in the same turn.

## Steps

### 1. Hear the fault

Read the repository facts first, as "Read the repository facts" in `issue-filing.md` says. Then start from the arguments: $ARGUMENTS

If there are none, ask what went wrong. Restate the fault in one sentence: what the user did, what they expected and what happened.

### 2. Gather context

Choose the group as `issue-filing.md` says. Read the group `CLAUDE.md` and the layout doc to find the folders for the app or service. Then run the intake workflow. The workflow script is in this plugin, so pass its path:

```
Workflow(scriptPath: "<plugin>/workflows/issue-intake.js", args: {
  kind: "bug",
  repo: "<owner/name>",
  group: "<group label>",
  title: "<the fault, in a few words>",
  summary: "<the one-sentence restatement>",
  paths: ["<folder on the path of the fault>"],
  keywords: ["<word>", "<word>"]
})
```

If the repository has no groups, leave out `group`.

Also search Hindsight, as "Project memory" in `issue-filing.md` says. The intended behavior can already be decided, and so can the status code or value that the code must give. A fault that contradicts a recorded decision is a bug. Behavior that matches one is a change request. Say so, and offer `/feature-planning`.

The workflow returns `issueSearch`, `duplicates`, `related`, `code` (the code that likely runs on this path) and `questions`. If `issueSearch` is `"failed"`, or `duplicates` or `related` is null, the issue search did not run. That does not mean there are no duplicates. Search by hand with `gh issue list --search` (with `--state all`) before you continue. If `questions` is null, write the questions yourself from the checklist. Tell the user about a duplicate at once. Ask: add the new details to it, or file a new bug. If the workflow cannot run, search by hand with the read commands from the tracking doc.

### 3. Fill the gaps

A report needs at least these items: the steps to reproduce, the expected result, the actual result, the environment and the severity. The environment is the app or service, the platform, the version or commit, and local or production. Ask for each missing item with AskUserQuestion, at most four questions in one call. Also ask for the evidence that exists: error text, log lines, a screenshot path.

Severity:

- **high:** data is lost or wrong, money is wrong, sign-in fails, or a main flow is blocked with no workaround
- **medium:** a main flow is broken, but a workaround exists
- **low:** cosmetic, or a rare edge case

If the repository defines its own severity scale in the tracking doc, use that scale. Offer a severity with the reason, and let the user change it.

### 4. Write the report

Write it in the bug template from `issue-filing.md`. Under "Suspected area", list the files from the workflow `code` result and any that you read. Say that they are not confirmed. Do not propose a fix unless the user asks for one.

Show the report to the user. Change it until they are satisfied.

### 5. File it

Follow "Approval and writes" in `issue-filing.md`. Add the bug label and the severity label from the tracking doc. End with the issue id and URL, and the related issue ids that got a comment.
