# Orchestrator Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the orchestrator finish PRs, remember open questions, and clean up after itself through code instead of instructions.

**Architecture:** Two new scripts own the state: `ledger.py` (questions, requests, decisions, landings, PR reviews and holds) and `pr_ready.py` (one live blocker per PR, and promotion out of draft). A background Stop hook runs the watchdog, which calls both and wakes the session. The pane reads the same scripts.

**Tech Stack:** Python 3 standard library, TypeScript/TSX mod API, bash 3.2, `gh`, `git`.

**Spec:** `docs/superpowers/specs/2026-12-21-orchestrator-redesign-design.md`

## Global Constraints

- Python uses only the standard library and runs with `python3 -I`; each script adds its own folder to `sys.path`.
- Hooks start with `guard_lib.gate(<name>)`, end in `run_safely`, and do nothing without the session marker.
- State goes through `orch_state.state_dir()` and `write_json_atomic`; tests set `ORCHESTRATOR_STATE_DIR` to a temp folder. No test calls the network.
- Nothing merges, deploys or force pushes.
- Values: follow-up limit 150 lines; stall 60 min, back-off cap 4 h; re-ask 4 h; stale worktree 1 day; watchdog poll 60 s, recycle 1800 s.
- Version 4.0.0 is set only in `.claude-plugin/plugin.json`, in Task 8.
- Paths below are relative to `plugins/orchestrator/` unless they start with `docs/` or name another repo.
- Tests, all in parallel in one call: `(cd hooks && python3 -m unittest)`, `claude plugin test .`, and one `(cd scripts && python3 -m unittest test_<module>)` per module. `test_worktree_sweep` takes about 60 s, so split its test names into 4 parallel groups. "The scripts suite" below means every module.
- Baseline on 2026-12-21: everything passes except 3 tests in `test_score` (`test_by_model_section`, `test_denials_by_rule_in_ledger_and_report`, `test_no_prompt_text_reaches_ledger_or_report`). Task 1 fixes them first.

## Review Focus

1. Two sessions on one repo write the ledger at once: no item is lost (Task 1).
2. A dialog with several questions gets only some answered: only the others stay open (Task 2).
3. `gh` fails or GitHub answers `UNKNOWN` for mergeable: nothing is promoted and no false alarm fires (Tasks 3, 4).
4. A worktree's rescue branch name already exists: the earlier rescue is never overwritten (Task 6).
5. The session ends while the watchdog runs: the watchdog exits and leaves no orphan process (Task 4).

---

### Task 1: Ledger

**Files:** Create `scripts/ledger.py`, `scripts/test_ledger.py`. Modify `scripts/orch_state.py`, `hooks/guard_lib.py` (move `file_lock` to `orch_state`, re-export it from `guard_lib`).

**Interfaces — Produces:**
- `orch_state.project_slug(cwd) -> str`: `settings.main_checkout(cwd)` with `/` replaced by `-` (same as the priorities file). Import `settings` inside the function.
- `ledger.Ledger(cwd)`; file `<state_dir>/ledger/<slug>.json`, shape `{"next": int, "items": {id: item}, "prs": {number: pr}}`.
- Item: `{id, kind, text, options, status, answer, ref, created, last_asked, asked}`. `kind`: `question|request|decision|landing`. `status`: `open|answered|working|filed|dropped|done`. Ids are `Q-1`, `R-2`, `D-3`, `L-4` from one counter.
- `add(kind, text, options=(), ref=None, now=None) -> item`: an open item of the same kind and same whitespace- and case-normalized text is returned, with `asked += 1` and `last_asked` updated.
- `resolve(id, status, answer=None, ref=None) -> item`; `KeyError` for an unknown id. An `answered` question also adds a `decision` item with status `done`, text = question, answer = answer.
- `open_items() -> list`, `due(now, hours=4) -> list` (open question, request or landing whose `last_asked` is older), `mark_asked(ids, now)`, `find(words) -> list` (every word in text or answer, newest first).
- `pr(number) -> dict`, `set_pr(number, **fields)`: `{reviewed, risk, held_by, blocker, since, stalled_at, stall_wait}`.
- CLI: `add KIND TEXT [--ref R]`, `resolve ID STATUS [--answer A] [--ref R]`, `list [--open] [--json]`, `find WORDS...`.

- [ ] **Step 0:** Fix the 3 `test_score` failures. The fixtures use fixed dates that fell out of the report's 4-week window, so give `score.report` a `now=None` parameter and pass `2026-11-28` in those tests. Change no assertion. Commit `orchestrator: keep score test dates inside the report window`.
- [ ] **Step 1: Write failing tests**

```python
def test_same_open_question_is_one_item(self):
    a = self.led.add("question", "Merge  #12?", now=0)
    b = self.led.add("question", "merge #12?", now=50)
    self.assertEqual((a["id"], b["asked"], b["last_asked"]), (b["id"], 2, 50))

def test_answer_becomes_a_findable_decision(self):
    q = self.led.add("question", "Which isolation for the CI runners?")
    self.led.resolve(q["id"], "answered", answer="Shelve it")
    self.assertEqual(self.led.open_items(), [])
    self.assertEqual(self.led.find(["ci", "isolation"])[0]["answer"], "Shelve it")

def test_due_after_four_hours(self):
    self.led.add("request", "Add dark mode", now=0)
    self.assertEqual(self.led.due(4 * 3600 - 1), [])
    self.assertEqual(len(self.led.due(4 * 3600)), 1)

def test_parallel_writers_lose_nothing(self):
    # 8 subprocesses each run the CLI `add question "q<n>"`
    self.assertEqual(len(Ledger(self.repo).open_items()), 8)

def test_broken_file_is_kept_aside(self):
    # write "{" to the ledger file, then add one item
    self.assertEqual(len(self.led.open_items()), 1)
    self.assertTrue(glob.glob(self.path + ".broken-*"))
```

- [ ] **Step 2:** Run the scripts suite. Expected: FAIL, no module `ledger`.
- [ ] **Step 3:** Implement. Every change is read-modify-write under `file_lock(path + ".lock", 5)`; no lock raises `RuntimeError`, never a silent skip.
- [ ] **Step 4:** Run the scripts and hooks suites. Expected: OK.
- [ ] **Step 5:** Commit `orchestrator: add a ledger for questions, requests and decisions`.

### Task 2: Catch every question and bring it back

**Files:** Create `hooks/question_ledger.py`, `hooks/due_gate.py`, `hooks/test_question_ledger.py`. Modify `hooks/hooks.json`, `scripts/sweep.sh`.

**Interfaces — Consumes:** `Ledger`. **Produces:** config keys `question_ledger`, `due_gate`, `reask_hours`.

`question_ledger.py` runs on PreToolUse, PostToolUse and PostToolUseFailure with matcher `AskUserQuestion`. Pre adds each question as open. Post resolves each question that has an answer. Saving at Pre makes the result right whichever event a timeout fires. `answers_of(tool_response) -> dict[str, str]` reads the `answers` object, or `"question"="answer"` pairs from text; a text that starts with `No response after` gives `{}`.

- [ ] **Step 1: Write failing tests**

```python
def test_timeout_leaves_it_open(self):
    self.pre("Merge order?"); out = self.post("No response after 60s — the user may be away from keyboard.")
    self.assertEqual(len(self.open()), 1)
    self.assertIn("Do not assume", out["hookSpecificOutput"]["additionalContext"])

def test_no_post_event_leaves_it_open(self):
    self.pre("Merge order?")
    self.assertEqual(len(self.open()), 1)

def test_partial_answers(self):
    self.pre("A?", "B?"); self.post({"answers": {"A?": "yes"}})
    self.assertEqual([i["text"] for i in self.open()], ["B?"])

def test_due_gate_blocks_once_then_waits(self):
    # one question last asked 5 h ago
    self.assertEqual(self.stop()["decision"], "block")
    self.assertIsNone(self.stop())            # marked asked, due again in 4 h

def test_due_gate_blocks_a_draft_handover(self):
    # reply "Please merge #12", PR 12 is a draft
    self.assertIn("#12 is a draft", self.stop(reply="Please merge #12")["reason"])
```

- [ ] **Step 2:** Run the hooks suite. Expected: FAIL.
- [ ] **Step 3:** Implement both. Context after a miss, exact: `Saved as <id>. Do not assume the answer. Go on with work that does not need it; it will be asked again.` Block reason for due items, exact lead: `Ask these again with AskUserQuestion. For each, offer: work on it, file it, or drop it. Record the choice with ledger.py resolve.` The handover check matches `merge|review` directly before a PR number or URL, skips a match after `not` or `never`, and reads draft state with one `gh pr view`; a `gh` failure never blocks. Nothing blocks when `stop_hook_active` is true.
- [ ] **Step 4:** `sweep.sh --orchestrator` prints `OPEN ITEMS` with every open item (id, age, text cut at 100) before `STALLED`. Test: with one open item the output contains `Q-1`.
- [ ] **Step 5:** Run the hooks suite. Expected: OK.
- [ ] **Step 6: Live check.** In a scratch session with the plugin loaded and marked, ask a question and let it time out. Expected: `ledger.py list --open` shows it. Note in the commit which events fired.
- [ ] **Step 7:** Commit `orchestrator: save every question until it is answered`.

### Task 3: One blocker per PR, and promotion

**Files:** Create `scripts/pr_ready.py`, `scripts/test_pr_ready.py`.

**Interfaces — Consumes:** `Ledger.pr/set_pr/open_items`, `pr_watch.fetch(slug, numbers) -> {number: dict}`. Add `title`, `url` and `baseRefName` (key `base`) to `pr_watch.FIELDS` and `parse`. **Produces:**
- `blocker(pr, rec, open_question_ids, open_pr_numbers, covered) -> str`: the spec's order and exact words. Checks `NONE` counts as passing. Mergeable `UNKNOWN` gives `checks running`.
- `review_covers(cwd, reviewed, head, base) -> bool`: the spec's follow-up rule.
- `refresh(cwd, slug, now) -> list[dict]`: `{number, title, url, blocker, since, risk, draft}` for the user's open PRs; stores `blocker` and keeps `since` while it is unchanged.
- `promote(rows) -> list[int]`: for each draft row with blocker `ready`, runs `gh pr ready N`, then swaps `step:` labels for `ready for review`; returns the promoted numbers.
- CLI: `status [--json]`, `reviewed N --head SHA [--risk TEXT]`, `hold N --after PR|Q-ID`, `rework N` (clears the review, runs `gh pr ready N --undo`).

`review_covers`: true when equal. If `reviewed` is an ancestor of `head`, sum `git log --no-merges --numstat reviewed..head --not origin/<base>`, skipping `*.md`, `*.lock`, `*lock.json`, `*lock.yaml`, `*_snapshot.json`, `*.snap` and paths with `linguist-generated` set in `git check-attr`; true under 150. Otherwise compare `git patch-id --stable` of `origin/<base>...reviewed` and `origin/<base>...head`. Any git failure is false.

- [ ] **Step 1: Write failing tests** (real temp git repos for `review_covers`, a stubbed `gh` elsewhere)

```python
def test_merging_main_keeps_the_review(self):   # 500 lines arrive from main
    self.assertTrue(review_covers(self.repo, self.reviewed, self.merged_main, "main"))
def test_snapshot_does_not_count(self):         # 6209-line 0115_snapshot.json
    self.assertTrue(review_covers(self.repo, self.reviewed, self.with_snapshot, "main"))
def test_150_code_lines_need_a_review(self):    # 149 passes
    self.assertFalse(review_covers(self.repo, self.reviewed, self.plus_150, "main"))
def test_clean_rebase_keeps_the_review(self):
    self.assertTrue(review_covers(self.repo, self.reviewed, self.rebased, "main"))
def test_hold_clears_when_the_other_pr_merges(self):
    self.assertEqual(blocker(PR, {"reviewed": SHA, "held_by": 476}, set(), {476, 477}, True), "held by #476")
    self.assertEqual(blocker(PR, {"reviewed": SHA, "held_by": 476}, set(), {477}, True), "ready")
def test_never_promotes_without_a_recorded_review(self):
    self.assertEqual(blocker(PR, {}, set(), set(), False), "needs review")
def test_unknown_mergeable_is_not_ready(self):
    self.assertEqual(blocker({**PR, "mergeable": "UNKNOWN"}, REC, set(), set(), True), "checks running")
def test_failed_gh_ready_is_not_reported_as_promoted(self):
    self.assertEqual(promote([DRAFT_READY]), [])   # gh exits 1; labels untouched
```

- [ ] **Step 2:** Run the scripts suite. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the scripts suite, then `pr_ready.py status` in the-monorepo (read-only). Expected: OK, and one blocker with an age for each open PR.
- [ ] **Step 5:** Commit `orchestrator: mark reviewed pull requests ready from code`.

### Task 4: Watchdog

**Files:** Create `hooks/watchdog.py`, `hooks/test_watchdog.py`. Modify `hooks/hooks.json`. Delete `hooks/stop_watch.py` and its tests; keep reading its config key as an alias of `watchdog`.

**Interfaces — Consumes:** `pr_ready.refresh/promote`, `pr_watch.diff(old, new) -> [(code, reason)]`, `Ledger`, `worktree_sweep.py --stale 1 --apply --quiet` (Task 6; a missing flag is ignored). **Produces:** `tick(state, now) -> list[str]` (lines to wake with) and hook entry `{"type": "command", "command": "python3 \"${CLAUDE_PLUGIN_ROOT}/hooks/watchdog.py\"", "asyncRewake": true, "timeout": 86400}` on Stop.

One instance per session: a lock file `<state_dir>/watchdog/<session>.lock`; a second start exits 0. Each poll runs `tick`. Any lines go to stderr with exit 2, which wakes the session; the next Stop starts it again. After 1800 s with nothing to say it replaces itself with `os.execv`, passing its state file path. It exits 0 when its parent process is gone or the marker is removed.

- [ ] **Step 1: Write failing tests**

```python
def test_promotion_wakes_with_the_link(self):
    self.assertEqual(self.tick(), ["#476 is ready to merge: https://github.com/o/r/pull/476. Risk: cannot be undone"])
def test_stalled_draft_wakes_and_backs_off(self):
    # blocker "needs review" since t=0; ticks at 59, 60, 61, 180 and 181 minutes
    self.assertEqual(self.wakes, [60, 180])
def test_merge_opens_a_landing(self):
    self.assertIn("#476 merged. Follow the deploy, then close its task (L-1).", self.tick())
def test_gh_failure_is_quiet_until_the_tenth(self):
    self.assertEqual([bool(self.tick()) for _ in range(10)], [False] * 9 + [True])
def test_exits_when_the_parent_dies(self):
    # started by a short-lived parent with a 0.1 s poll
    self.assertEqual(self.proc.wait(timeout=5), 0)
def test_second_instance_exits(self): ...   # exit code 0 within 2 s while the first runs
```

- [ ] **Step 2:** Run the hooks suite. Expected: FAIL.
- [ ] **Step 3:** Implement. The stall wait starts at 60 min, doubles after each wake (60, 120, 240) and resets when the blocker changes.
- [ ] **Step 4:** Run the hooks suite. Expected: OK.
- [ ] **Step 5: Live check.** In a scratch session, set the poll to 5 s with a stub `gh` that reports a merge. Expected: the idle session wakes with the merge line, and after the next stop `pgrep -f watchdog.py` shows one process. If the harness caps the timeout, lower it to the cap and exit 2 with a one-line status just before it.
- [ ] **Step 6:** Commit `orchestrator: watch pull requests without being asked`.

### Task 5: Roles decide models

**Files:** Modify `scripts/settings.py`, `scripts/test_settings.py`, `hooks/agent_guard.py`, `hooks/test_hooks.py`.

**Interfaces — Produces:** `settings.resolve(role, merged) -> (skill or None, model)`, which replaces `handoff_for`. New default roles `orchestrator: "opus"` and `advisor: "fable"`, which must be Claude models. Any other role name in `"models"` is allowed and may use `handoff.name`. The role `review` may use `handoff.name` too (approved by the user on 2026-12-22: the handoff worker goes before Sonnet for fix-round reviews). `prReview`, `escalation`, `oneWayDoor`, `fallback`, `orchestrator` and `advisor` stay Claude models.

The guard requires a line `Role: <name>` in the first 5 lines of the prompt of every Agent start in a marked session. It denies, naming the exact fix, when the role is missing or unknown, when `model` differs from the role's model, or when the role is handed off and the prompt has no `Handoff failed: <reason>` line. It denies instead of rewriting the input, because auto mode can refuse a rewritten call. The worktree and fork rules stay. The rule about types that pin no model goes; the role covers it.

- [ ] **Step 1: Write failing tests**

```python
def test_role_model_mismatch(self):
    self.assertIn('role "review" uses model "sonnet"', self.deny("Role: review", model="opus"))
def test_missing_role_lists_roles(self):
    self.assertIn("Role: <", self.deny("Fix the bug", model="sonnet"))
def test_handed_off_role(self):
    self.assertIn('load the skill "athena-handoff"', self.deny("Role: worker", model="sonnet"))
    self.assertIsNone(self.deny("Role: worker\nHandoff failed: needs MCP", model="sonnet"))
def test_review_may_be_handed_off(self):      # models.review = "athena", handoff.name = "athena"
    self.assertEqual(settings.resolve("review", self.merged), ("athena-handoff", "sonnet"))
def test_full_review_stays_claude(self):
    with self.assertRaises(settings.SettingsError): self.load({"models": {"prReview": "athena"}, "handoff": ATHENA})
def test_custom_role(self):
    self.assertEqual(settings.resolve("docs", self.load({"models": {"docs": "haiku"}})), (None, "haiku"))
```

- [ ] **Step 2:** Run both Python suites. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run both suites, then `settings.py --project ~/git/personal/rizowskillc/the-monorepo`. Expected: OK, and `worker -> athena-handoff, fallback sonnet`.
- [ ] **Step 5:** Commit `orchestrator: the role of a task picks its model`.

### Task 6: Stale worktrees

**Files:** Modify `scripts/worktree_sweep.py`, `scripts/test_worktree_sweep.py`.

**Interfaces — Produces:** flag `--stale DAYS` (not with `--done` or `--idle`); `is_agent_tree(path) -> bool`; `rescue(wt) -> (branch or None, error or None)`.

Candidates pass `is_agent_tree` and have no process inside, no lock other than one that starts with `claude agent`, and no sign of work for DAYS (`last_touched` plus the mtime of each changed file). A live pid in an agent lock does not keep the tree: the lock names the session, which outlives the agent. A failed `lsof` keeps every tree.

`rescue` runs when files are uncommitted or HEAD is on no remote ref and no branch. It builds a commit with a temporary `GIT_INDEX_FILE`, `git add -A`, `write-tree` and `commit-tree`, so no hook runs and the tree is not changed. It then creates `refs/heads/rescue/<folder>` with an all-zero old value, so an existing branch makes it fail; on failure it tries `-2` to `-9`. Only after `git rev-parse` confirms the ref does `git worktree remove --force` run.

- [ ] **Step 1: Write failing tests** (real temp repos)

```python
def test_dirty_tree_is_rescued_then_removed(self):   # one edited and one untracked file
    self.assertFalse(os.path.exists(self.tree))
    self.assertEqual(self.show("rescue/agent-a1:new.txt"), "draft\n")
def test_detached_unpushed_commit_survives(self):
    self.assertEqual(self.rev("rescue/agent-a1"), self.head)
def test_existing_rescue_branch_is_untouched(self):
    self.assertEqual((self.rev("rescue/agent-a1"), self.exists("rescue/agent-a1-2")), (self.old, True))
def test_own_env_file_keeps_the_tree(self):          # a copy equal to main's does not
    self.assertIn("KEEP", self.out)
def test_user_worktree_is_never_a_candidate(self):   # ../repo-preview, idle 30 days
    self.assertTrue(os.path.exists(self.preview))
def test_file_edited_an_hour_ago_keeps_the_tree(self): ...    # tree still exists
def test_dry_run_changes_nothing(self): ...          # same worktree list and refs before and after
```

- [ ] **Step 2:** Run the scripts suite. Expected: FAIL.
- [ ] **Step 3:** Implement. Leave the other modes as they are.
- [ ] **Step 4:** Run the scripts suite, then a dry run in the-monorepo with `--stale 1 --no-fetch`. Expected: OK, and the list holds only `agent-*` folders. Show the user this list before the first `--apply` there.
- [ ] **Step 5:** Commit `orchestrator: remove agent worktrees idle for a day`.

### Task 7: The pane

**Files:** Modify `hooks/register.tsx`, `hooks/questions.ts`, `hooks/tasks.ts`, `hooks/register.test.tsx`, `types/index.d.ts`, `.claude-plugin/plugin.json`. Create `hooks/state.ts`. Delete `hooks/review.ts`, `hooks/review.test.tsx` and the options `reviewPane` and `reviewLabel`.

**Interfaces — Consumes:** `pr_ready.py status --json`, `ledger.py list --open --json`. **Produces:** `readState($) -> Promise<{ready: {number, title, url}[], needsYou: {id, text, created}[]} | undefined>`; `isQuestionText(text: string): boolean`; `classifyText(prompt, previousReply)`.

Sections in order: `WORKING ON` (tasks whose status matches `/^(doing|in progress)$/i`, plus the type and run time of an active agent whose description contains the task id), `READY TO MERGE` (non-draft rows with blocker `ready`, as links), `QUESTIONS` (`Needs you:` ledger questions with their age, then the user's own questions). An empty section is not drawn; with none, one line: `Nothing in progress.` The source, count and refresh header goes; errors still show.

`isQuestionText` is false for text without `?` that has 3 words or fewer. Longer text goes to the classifier with the last 1,000 characters of the previous reply and the line: `A reply that answers or approves something in the previous message is a "task".`

- [ ] **Step 1: Write failing tests**

```tsx
test('a short reply is never a question', () => {
  for (const t of ['yes', 'Do it', 'ok merge']) expect(isQuestionText(t)).toBe(false)
  expect(isQuestionText('why?')).toBe(true)
})
// draw() renders the pane to text, as the existing tests do
test('draws only current work, ready PRs and questions', async () => {
  const text = await draw({ tasks: [DOING, REVIEW, TODO], prs: [DRAFT_476, READY_625], open: [Q1] })
  expect(text).toContain('#625'); expect(text).toContain('Needs you: isolation')
  expect(text).not.toContain('#476'); expect(text).not.toContain(REVIEW.title); expect(text).not.toContain(TODO.title)
})
test('a failed read keeps the last good list', async () => { /* second read exits 1: #625 is still drawn */ })
```

- [ ] **Step 2:** Run `claude plugin test .`. Expected: FAIL.
- [ ] **Step 3:** Implement. Update the existing tests that assert the old header and status groups, and list each changed assertion in the commit body.
- [ ] **Step 4:** Run `claude plugin test .` and `claude plugin validate .`. Expected: pass.
- [ ] **Step 5:** Open the pane in a real session and take a screenshot for the PR.
- [ ] **Step 6:** Commit `orchestrator: show only current work, ready pull requests and questions`.

### Task 8: Instructions and release

**Files:** Rewrite `skills/orchestrator/SKILL.md`. Modify `references/{pr-rules,pr-strategy,hooks,panes,sweep-and-watch,tracker}.md`, `agents/worker.md`, `README.md`, `.claude-plugin/plugin.json` (4.0.0). Delete `references/closing-tasks.md`. Create `scripts/test_skill.py`.

SKILL.md keeps: role, priorities file, launch, briefs, review gate, reporting, spend. It must say:
- Only ready PRs go to the user. After the one full review, run `pr_ready.py reviewed`. Run `rework` when behavior changes.
- Record a request that is not finished in the same turn with `ledger.py add request`. Search `ledger.py find` before asking about something that may be settled.
- Close a task when its landing closes. Reopen the same task, with details, for more work.
- Every brief starts with `Role: <name>`.
- Fix-round reviews go to the `review` role, handoff first. The one full review stays on `prReview`. An auth or security change gets a Claude review of every fix round.
- To continue old work, start a fresh worktree from the PR branch or its `rescue/` branch.

- [ ] **Step 1: Write failing tests** in `test_skill.py`: SKILL.md has at most 200 lines; every `<name>.py`, `<name>.sh` and `references/<name>.md` it names exists; no skill or reference file contains `Ask me to close`, `stop_watch` or `Run on Opus`; every hook command in `hooks.json` names an existing file.
- [ ] **Step 2:** Run it. Expected: FAIL on the line count.
- [ ] **Step 3:** Rewrite. Drop text that code now enforces and general advice that Opus 5.6 follows without being told. Move a brief's evidence steps to `references/pr-rules.md`.
- [ ] **Step 4:** Run all three suites and `claude plugin validate .` from the repo root. Expected: pass.
- [ ] **Step 5: Live check.** Launch the orchestrator in a scratch repo with one task. Expected without prompting: a role in the brief, a recorded review, a PR that leaves draft, and a report that names no draft.
- [ ] **Step 6:** Commit `orchestrator 4.0.0: shorter instructions`, push, open the PR.

### Task 9: The monorepo's gates (repo `Rizowskillc/the-monorepo`, own branch and PR)

The controller session does this task itself: that repo does not let workers edit `.claude/hooks`. Start from `origin/main`. Do not touch `__tests__/finish-gate.test.mjs`; another session has a PR open for it.

**Files:** Modify `.claude/hooks/lib.mjs`, `pr-ready-gate.mjs`, `finish-gate.mjs`, `review-record.mjs` or `review-finish.mjs`, `docs/hooks.md`, and tests `__tests__/{lib,pr-ready-gate}.test.mjs`.

Reviews by athena are Task 10, a separate PR.

**Interfaces — Produces:** `followUpLines(cwd, from, to, base) -> number | null` in `lib.mjs`, with the same skip list as Task 3; `diffLines` skips the same files. `missingReviews(head, records, isBase, isSmall, isFollowUp = () => false)`: a chain may start at a reviewed head `r` when `isFollowUp(r, head)` is true (`r` is an ancestor and `followUpLines` is under 150).

- [ ] **Step 1: Write failing tests**

```js
test("a small follow-up keeps the review", () => {
  assert.deepEqual(missingReviews(HEAD, both(BASE, MID), isBase, () => false, (a, b) => a === MID && b === HEAD), []);
});
test("a follow-up without any full review is not enough", () => {
  assert.deepEqual(missingReviews(HEAD, [], isBase, () => false, () => true), ["code-review", "simplify"]);
});
test("generated snapshots do not count", () => { /* temp repo: 6209-line *_snapshot.json plus 10 code lines */
  assert.equal(diffLines(repo, base, head), 10);
});
```

- [ ] **Step 2:** Run `pnpm test:hooks`. Expected: FAIL.
- [ ] **Step 3:** Implement and update `docs/hooks.md`.
- [ ] **Step 4:** Run `pnpm test:hooks`. Expected: pass.
- [ ] **Step 5:** Commit `hooks: a small follow-up keeps its review`, push, open the PR.

### Task 10: Athena's reviews count for fix rounds (repo `Rizowskillc/the-monorepo`, own PR; the controller does it)

Starts when the user has created the GitHub App and the worker in `rizowski/athena` posts the record below. It does not hold up Tasks 1 to 9.

**The proof is a GitHub check run, not a comment.** Only the app that owns a check run can create or change it, while an account with write access can edit another author's comment. Record: name `athena-review`; `app.id` equals the app; `head_sha` is the reviewed head; `external_id` is the Kanzo task, for example `core#280`; `status` `completed`; `conclusion` `success` (no findings) or `neutral` (findings listed), never `failure`; `output.summary` is one JSON line `{"v":1,"pr":628,"start":"<40 hex>","head":"<40 hex>","skills":["code-review","simplify"]}`. The worker, not the agent, resolves both shas and refuses a mismatch.

**Files:** Create `.claude/hooks/athena-review.mjs`, `__tests__/athena-review.test.mjs`. Modify `pr-ready-gate.mjs`, `docs/hooks.md`.

**Interfaces — Produces:** `ATHENA_APP_ID` (a constant in the file); `athenaRecords(checkRuns, prNumber) -> [{skill, start, head, task}]`.

Limits: a record extends a chain only when the chain below it ends in a full Claude review of both skills that starts on the base branch; a PR that changes auth or security code ignores athena records.

- [ ] **Step 1: Write failing tests:** an app record covers a fix round after a full Claude review; it does not count as the only review; another app id, another PR number, a `head` that differs from `head_sha`, a short sha, an unfinished run and broken JSON each give no record; a security PR ignores the record; a failed `gh` call gives no records.
- [ ] **Step 2:** Run `pnpm test:hooks`. Expected: FAIL.
- [ ] **Step 3:** Implement with `gh api repos/<slug>/commits/<sha>/check-runs?check_name=athena-review&filter=all`.
- [ ] **Step 4:** Run `pnpm test:hooks`. Expected: pass. Then check one real athena review on an open PR.
- [ ] **Step 5:** Commit `hooks: count athena reviews of fix rounds`, push, open the PR.
