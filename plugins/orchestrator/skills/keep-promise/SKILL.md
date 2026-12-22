---
name: keep-promise
description: Prove that the code keeps a business promise, or find the input that breaks it, then write failing tests for a break and open a draft PR with them. Use for "keep-promise", "prove the code keeps ...", "can a user ... twice", "find a way to use the promo code twice", or any claim about a business rule paired with a challenge to break it.
argument-hint: <promise>. <challenge to break it>
---

# Keep promise

You get a promise and a challenge. You decide whether the code keeps the promise, and you
show the proof step by step. If the code does not keep it, you document the exact input that
breaks it.

- Promise: a statement about a business rule. Example: "A promo code works once per customer."
- Challenge: a statement that tries to prove otherwise. Example: "Find a way to use it twice."

## Input

Read the promise and the challenge from the arguments. If either one is missing, ask for
both with AskUserQuestion (plain text if that tool is absent) and do nothing else until you
have them. Show one example pair in the question.

Restate the promise in one sentence and name its terms (who, what, how many, in what
window). If a term is vague, for example "customer" could mean a user, an email or a
device, list the readings and test each one. Do not guess one.

## Rules

- The analysis is read only. Change no code, run no deploy, write nothing to a database, send
  nothing to a real service. After the verdict, the only writes are the test commit and the
  fix commit on a new branch, and the draft PR (see "After the verdict").
- Never deploy, never touch production or shared data, never push to the default branch,
  never merge, never force push. Follow the repo's own CLAUDE.md for branch and commit rules.
- If a hook or CI check fails because the tests fail on purpose, report it. Never disable a
  hook or skip a test to get past it.
- You may run the existing tests, or a local throwaway check against a local database, only to
  confirm a break you already found by reading. Say that you ran it and what it did. Never run
  anything against production or shared data.
- Judge by the code, not by names or comments. A function called `assertOnce` proves
  nothing until you read it.
- No fix unless the user says so when you ask after the tests are pushed.

## Steps

1. **Find every entry point** that can reach the promise before you judge any of them.
   Search for each place that creates, changes or reads the state that the promise is
   about: API routes, webhooks, background jobs, CLI scripts, admin tools, imports, database
   functions and triggers, and client code that writes directly. A promise kept on one
   path and not on another is a broken promise. List the entry points with file:line.
2. **Name the enforcement layers** on each path: application check, database constraint,
   unique index, lock or transaction (and its isolation level), row-level security, cache
   or idempotency key. Say which layer is the real guard.
3. **Run the challenge against each path.** Try the usual ways to break a once-only or
   limit rule:
   - Repeat the request, with a retry or a replay after a failure.
   - Run two requests at the same time. A check followed by a write, with no lock, no
     unique index and no atomic update, is a race. Examine it.
   - Change the identity: another case of the email, a plus alias, a second account, a
     deleted and recreated user, another tenant.
   - Change the input: other casing or spacing in a code, a different currency or
     quantity, a negative number, a missing field, an extra field.
   - Use a different path: the admin route, the import, the mobile API, a direct database
     write.
   - Break the order: cancel, refund, expire or delete, then use again. Check that a
     failed step rolls back what it counted.
4. **Write the proof chain** (see Output). Read each cited range before you cite it.

## Output

Start with the verdict on its own line: **Kept**, **Broken** or **Unproven**.

### Proof chain

Numbered steps. Each step has:

- the file and line range, for example `src/promo/redeem.ts:41-58`;
- what that code does, in plain words;
- why it keeps the promise against the challenge, or where it fails.

Cover every entry point from step 1. End with the layer that holds the promise.

After the verdict, add to the report the branch, the commit shas and the PR URL (when there
is one).

### Kept

All paths hold. State the guard for each path and note any assumption, for example "relies
on the unique index in `migrations/0042.sql:7`, which exists only if the migration ran".

### Broken

When a block of code contradicts the promise, stop and document the proof:

- **Starting state**: the data that must exist (the code, the user, the counts).
- **Input sequence**: the exact requests in order, with method, path, headers that matter and
  bodies. For a race, say how many run at once and the timing, and which interleaving of
  lines wins.
- **Where it fails**: the file and line range where the promise stops holding.
- **Promised and observed**: what the promise says should happen, and what happens.
- **Smallest fix** (optional): one line.

Then follow "After the verdict".

### Unproven

You could not prove either result. Say what you did not read (a service, a stored
procedure, a migration, a config value, a third-party call) and what would settle it.
Never say Kept on a guess.

## After the verdict

The analysis above stays read only. These steps come after it.

### Broken: failing tests first, then an optional fix

1. **Write the tests.** Turn the counterexample into one or more tests, in the target repo's
   own test style and location. Write one test per breaking path. A race gets a deterministic
   concurrency test, for example two requests started together against a real test database,
   never a sleep.
2. **Prove they fail for the stated reason.** Run them on the current code. The failure must
   be the broken promise (for example "expected one redemption, got two"), not a setup error,
   a missing import or a timeout. If a test fails for another reason, fix the test.
3. **Branch and commit.** Create a branch from the repo's up-to-date default branch, following
   the repo's own branch and commit rules. Never commit on the default branch. Commit the
   failing tests as the FIRST commit, with a message that names the promise.
4. **Push and open a DRAFT PR.** The body has the promise, the challenge, the verdict, a
   summary of the proof chain, the reproduction, and a clear note that the tests fail on
   purpose until a fix lands.
5. **Ask the user** with AskUserQuestion (plain text if absent): fix now in this PR, leave the
   draft PR with the tests only, or drop it.
   - Fix now: make the smallest fix as a SECOND commit. Run the new tests to show they pass.
     Run the repo's checks. Push, and update the PR body. The PR stays a draft until the
     user's normal review gate says otherwise.
   - Leave it: stop with the draft PR of failing tests.
   - Drop it: close the draft PR and delete the branch you created. Leave nothing behind.

### Kept: guard tests

Offer with AskUserQuestion to add guard tests that pin the promise, so a later change cannot
break it silently. These pass now. If the user agrees, use the same branch and draft PR flow
with one commit. If not, stop.

### Unproven

Write no tests. Say what would settle it.

## Cost

The code read is the large part of the work. When the orchestrator runs this skill, it gives
the read to read-only agents. Each prompt starts with its role, and `settings.py` names the
model or the handoff of that role: `Role: lookup` to locate the entry points, and `Role: review`
to judge the chain. The next line is `Read-only: change nothing.` Pass on the promise, the
challenge and these rules, and ask for the proof chain with file:line citations. Check the cited
lines of any Broken verdict yourself before you report it. Do not read the code in the
orchestrator's own context.

The orchestrator gives the test writing and the fix to a `Role: worker` agent in a worktree. Pass
it the verdict, the proof chain, the reproduction and these rules.
