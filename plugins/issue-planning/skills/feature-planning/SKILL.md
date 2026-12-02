---
name: feature-planning
description: Plan a feature for the current repository. Ask about every unclear point, then file the approved plan as a GitHub issue. The issue links to its design artifact and related issues. Use when the user says "/feature-planning", "plan a feature", "design a feature" or "write a feature request".
argument-hint: "[feature idea]"
allowed-tools:
  - ToolSearch
  - AskUserQuestion
  - Read
  - Workflow
  - Artifact
  - Bash(gh issue list:*)
  - Bash(gh issue view:*)
  - Bash(gh project list:*)
  - Bash(gh repo view:*)
  - mcp__hindsight__hindsight_search_pages
  - mcp__hindsight__hindsight_read_page
  - mcp__hindsight__hindsight_reflect
  - mcp__hindsight__hindsight_capture_initiative
disallowed-tools: Edit NotebookEdit
---

# Feature planning

This skill plans a feature. It does not build it. The result is one GitHub issue that a later session can pick up.

`issue-filing.md` in this folder has the shared rules: the repository facts, the group choice, related issues, the design artifact, the issue template and the approval step. Read it before step 1.

Plugin folder: `"${CLAUDE_PLUGIN_ROOT}"`, called `<plugin>` below. If that text was not replaced with a path, use `"${CLAUDE_SKILL_DIR}/../.."`, or the newest version under `~/.claude/plugins/cache/rizo-ai-skills/issue-planning/`.

## Tools

Use only these tools while this skill runs:

- Bash, only for the `gh` commands that `issue-filing.md` names
- the Hindsight MCP (`mcp__hindsight__*`) for the project memory, as `issue-filing.md` shows. It is optional.
- AskUserQuestion, for every question to the user
- Read, to read files in this repository
- Workflow, only for the `issue-intake` workflow
- Artifact, only for a design artifact
- Skill (`artifact-design`) and Write, only for the design page, and only in the scratchpad directory. Each use asks for permission.

Do not edit repository files, run other shell commands, start other agents or use other MCP servers. If the plan needs something that these tools cannot give, say so and ask the user.

These limits last until the issue is filed or the user ends the planning, even after the user replies in plain text. Claude Code enforces the frontmatter limits only in the turn that starts the skill. From the second turn on, only these rules hold. Ask with AskUserQuestion where you can, because its answers stay in the same turn.

## Steps

### 1. Understand the idea

Read the repository facts first, as "Read the repository facts" in `issue-filing.md` says. Then start from the arguments: $ARGUMENTS

If there are none, ask the user what the feature is. Then restate it in two or three sentences: who it is for, what they can do after it ships, and which project it touches (the layout doc lists them). Ask the user to confirm or correct this.

### 2. Gather context

Choose the group as `issue-filing.md` says. Then run the intake workflow. The workflow script is in this plugin, so pass its path:

```
Workflow(scriptPath: "<plugin>/workflows/issue-intake.js", args: {
  kind: "feature",
  repo: "<owner/name>",
  group: "<group label>",
  title: "<working title>",
  summary: "<the confirmed restatement>",
  paths: ["<folder that the feature touches>"],
  keywords: ["<word>", "<word>"]
})
```

If the repository has no groups, leave out `group`. `paths` are the folders that you expect the feature to touch, from the layout doc and the group `CLAUDE.md`. If you do not know the folders yet, pass the project folder.

Also search Hindsight, as "Project memory" in `issue-filing.md` says. A past decision or an open initiative can settle a question before you ask it. It can also show that the idea was tried and dropped.

The workflow returns `issueSearch`, `duplicates`, `related`, `code` (what exists today, with file paths) and `questions`. If `issueSearch` is `"failed"`, or `duplicates` or `related` is null, the issue search did not run. That does not mean there are no duplicates. Search by hand with `gh issue list --search` (with `--state all`) before you continue. If `questions` is null, write the questions yourself from the checklist. Tell the user about any duplicate at once, and ask whether to continue. If the workflow cannot run, search by hand with the read commands from the tracking doc, and ask the questions yourself.

### 3. Resolve the open points

Combine the workflow questions with your own. Ask about anything that changes the plan. Examples: the users, the scope edges, the data, permissions, error cases, offline cases, the platforms and the success test. Do not ask what the code, the docs or the user already answered.

Ask with AskUserQuestion, at most four questions in one call. Give each option a short consequence. Put a recommended option first and mark it "(Recommended)". Repeat until no question changes the plan. A point that the user wants to leave open goes under "Open questions" in the issue.

### 4. Write the plan

Write the plan in the feature template from `issue-filing.md`. Base "Projects and files" on the code that the workflow found and on files that you read. Mark a guess as a guess.

Decide whether the feature needs a design. If it does, make the design artifact as `issue-filing.md` says, and iterate on it with the user.

Show the whole plan to the user. Change it until the user is satisfied.

### 5. File it

Follow "Approval and writes" in `issue-filing.md`. The `gh` write commands are left out of `allowed-tools` on purpose. The permission prompt is then one more gate before any write.

Then record the plan as an initiative in Hindsight, as "Project memory" in `issue-filing.md` says. If Hindsight is not available, skip this.

End your report with these items. First, the issue id and URL. Next, the design link (when there is one). Then the related issue ids that got a comment. Last, the Hindsight page (when there is one).
