# Filing a request as a GitHub issue

The `feature-planning` and `bug-report` skills both follow this file. This file holds the shared rules. It holds no fact about one repository. The repository gives its own facts in its tracking doc.

## Tools

Use the `gh` commands from the repository tracking doc through Bash. Use no other shell command. The skills allow only the read commands (`gh issue list`, `gh issue view`, `gh project list`, `gh repo view`) without a prompt. In the turn that starts the skill, each write asks for permission. From the second turn on, that limit no longer holds. Write only after the user approves, as "Approval and writes" says.

An issue id looks like `#12`.

## Read the repository facts

Do this before you ask the user anything. Read the files in one parallel step once you know their names. The facts come from the repository you work in, never from this plugin.

1. Read the work-tracking section of the `CLAUDE.md` at the repository root. It names the tracking doc. In many repositories this is `docs/tracking.md`. When `CLAUDE.md` names none and `AGENTS.md` exists, read `AGENTS.md`.
2. Read the tracking doc. Look for these facts:
   - the owner and the repository name (`owner/name`)
   - for a repository with groups: how to choose a group, its label and its GitHub Project title
   - the labels, and which label kinds exist (type, severity, design and so on)
   - the Status values of the Projects, and the value for a new issue
   - the `gh` commands for filing, reading and updating issues
   - the issue templates (the repository can have its own)
   - rules for the issue text, for example the style, or words that a commit must not use
3. Find the layout doc. The tracking doc or `CLAUDE.md` links it. Often it is `docs/layout.md`. Read it, and read the `CLAUDE.md` of the group or folder that the request touches. Use them to find the folders that the request touches.
4. If a fact is missing, use these defaults. Say so to the user.
   - Owner and name: run `gh repo view --json nameWithOwner --jq .nameWithOwner`.
   - Templates: the ones in this file.
   - Approval and style: the ones in this file.
5. If the repository has no tracking doc, ask the user once with AskUserQuestion. Ask for the owner and name, the GitHub Projects (or none), the labels, and the Status values. Then offer to write a tracking doc in this format. A tracking doc has these sections: `Groups` (a table of path prefix, label and Project title), `Labels`, `Status`, `Commands`. Do not write the doc yourself while a skill limit forbids edits. Tell the user which file to add, and give them its text.
6. Never create a Project or a label. If a label or a Project that you need does not exist, stop and tell the user.

Keep these facts for the rest of this run. Use `<owner/name>` below for the repository.

## Project memory (optional)

Hindsight holds a project memory: past decisions and their reasons, conventions, and the initiatives in flight. The `mcp__hindsight__*` tools must be available for this part. To check, call `ToolSearch(query: "select:mcp__hindsight__hindsight_search_pages,mcp__hindsight__hindsight_read_page,mcp__hindsight__hindsight_reflect,mcp__hindsight__hindsight_capture_initiative")`. When the search finds no such tool, skip this whole part without an error. Do not mention it to the user.

- **Before you ask the user anything,** call `hindsight_search_pages` with the feature or the fault in a few words. Read the pages that match. When a page is too shallow to give the reason behind a decision, call `hindsight_reflect`.
- **Memory is a past record.** Check a remembered claim against the code before the plan rests on it. If the two disagree, say so.
- **Credit it.** Memory can shape the plan or the report. Then start that part with a quote line `> From Hindsight memory (<page>)`, and give the facts you used.
- **After a feature issue is filed,** call `hindsight_capture_initiative` with the issue title and a summary: the problem, the chosen scope, what you left out and why, the issue id and the design link. Bug reports are not initiatives, so skip this for them.

## Pick the group

If the tracking doc names no groups, skip this part. Pass no group to the workflow, and add no group label.

1. Find the group that the request touches in the groups table of the tracking doc. Read the `CLAUDE.md` of that group for the project ids. If the request touches two groups, ask which one owns it. If the group is not clear, ask with AskUserQuestion. Never guess.
2. Look up the Project number with the `gh project list` command from the tracking doc. Keep it for filing. A scope error ("missing required scopes") is not an empty result: stop and tell the user to run `gh auth refresh -s read:project,project`. An empty result means the Project does not exist. Stop and tell the user. Do not create a Project or a label.
3. A new group needs its label and its Project before the first issue. Tell the user. Do not make them yourself.

## Find related issues

The `issue-intake` workflow does this search. If you search by hand, use the read commands from the tracking doc with `--state all`, so closed issues count too.

The `issue-scout` agent defines a duplicate and a related issue. Use the same rules. Show a duplicate to the user and ask: add to it, or file a new issue anyway.

Links go in two places:

- In the new issue, a `## Related` section with one line per issue: `- #7: blocks this` or `- #9: same settings screen`. GitHub links each `#7` both ways on its own.
- On each related issue, one comment that says how: `Related: #14 (<title>). <one sentence on how>.`

## Design artifact

A feature that adds or changes a screen, a flow or a visible component needs a design. A change with no visible part needs none. If you are not sure, ask. If the Artifact tool is not available, skip this part. Write `Design: not made yet` in the issue, and tell the user.

When a design is needed:

1. Call the Artifact tool with `action: "quickstart"` and `intent: "design"`. Follow what it returns. If the result says to, load the `artifact-design` skill.
2. If the tracking doc or the repository `CLAUDE.md` names a design canvas or a design style, follow it.
3. Write the page only into the scratchpad directory, never into the repository.
4. Publish it and show the user the link. Change it until the user accepts it.
5. Put the URL in the issue under `## Design`.

If the user wants to file the issue before the design exists, write `Design: not made yet` under `## Design`. When the repository has a design label in its tracking doc (often `needs-design`), add it.

## Write the issue

- **Title:** short and concrete. For a feature, use the imperative ("Show the order total on the cart page"). For a bug, state the fault ("Cart page shows the wrong order total").
- **Labels:** use only labels that the tracking doc lists. A feature gets the feature label. A bug gets the bug label. When the repository has groups, add the group label. When it has severity labels, a bug also gets one. Use no other label.
- **Project and Status:** the group's Project, and the Status for a new issue from the tracking doc (often `Todo`). When the repository has no Project, skip this.
- **Body:** Markdown. Use the repository template. If the repository has none, use the template below for the kind of request.
- **Style:** follow the tracking doc. If it names none, write plain English with short sentences, no em-dashes and no contractions.

### Feature template

```markdown
## Problem

Who has the problem, and what it costs them today.

## Proposal

What changes, in a few sentences.

## Scope

- In: ...
- Out: ...

## Acceptance criteria

- [ ] ...

## Projects and files

- <project id>: <path> (what exists there today)

## Design

<artifact URL>, or "Not needed", or "Not made yet".

## Related

- #7: ...

## Open questions

- ... (only the questions that the user chose to leave open)
```

### Bug template

```markdown
## Summary

One sentence on the fault.

## Steps to reproduce

1. ...

## Expected

...

## Actual

...

## Environment

App or service, platform, version or commit, local or production.

## Severity

high, medium or low, and why.

## Evidence

Log lines, error text, screenshots (as file paths) or links.

## Suspected area

- <path> (from reading the code; not confirmed)

## Related

- #7: ...
```

Leave out a section that has nothing in it. Steps to reproduce, Expected and Actual are required for a bug.

## Approval and writes

1. Show the user the full issue: group, Project, title, labels and body. Also show the list of comments that you will add to related issues.
2. Ask with AskUserQuestion: "File it", "Change it" or "Do not file".
3. Only after "File it": create the issue. Add it to its Project and set its Status. Use the commands from the tracking doc. Pass the body on stdin with `--body-file -`. Then comment on each related issue with the new id.
4. Report the new issue id and URL, and the ids that got a comment.

To add to an existing issue instead, add the new details as a `gh issue comment`. Prefer the comment. `gh issue edit --body-file -` replaces the whole body, so use it only if the body itself must change. Then read the current body first with `gh issue view <number> --json body`, append the new text to it, and pass the combined text. Ask for the same approval first.
