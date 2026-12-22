#!/usr/bin/env python3
"""Give each open PR of the user one blocker, and take reviewed PRs out of draft.

Usage: python3 -I pr_ready.py status [--json] [--max-age SECONDS]
       python3 -I pr_ready.py reviewed N --head SHA [--risk TEXT]
       python3 -I pr_ready.py hold N --after PR|Q-ID|none
       python3 -I pr_ready.py rework N

The blocker is the first of: conflict, checks failing, needs review, held by #N,
held by question Q-N, checks running; else ready. A PR that was marked ready and is a draft
again is "put back in draft" unless it has a conflict or a failed check, and it stays a draft
until `reviewed` runs again. A PR is not ready until its head has been seen for 120 s.
`reviewed` records a full review of the PR's head or of one of its own commits. Later commits
keep that review while they change fewer than 150 lines of code. `rework` clears the review, puts the PR back in draft and labels it
`step: fixing review`. `hold N --after none` removes a hold.

`status` changes nothing on GitHub. It writes the ledger, and for a reviewed PR it
may fetch commits (never a local branch, the index or the checkout). Promotion is
`promote()`, and `ready_again()` finds the PRs out of draft that were blocked and are
ready again. Only other scripts call these two.

Every read of the rows is saved in the state folder. `status --max-age SECONDS` prints the saved
rows, and asks GitHub nothing, when they are younger than that. `reviewed`, `hold`, `rework` and a
promotion drop the saved rows.

Exit codes: 0 done, 1 gh, git or the ledger failed, 2 bad usage.
"""

import argparse
import contextlib
import fnmatch
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orch_state  # noqa: E402
import pr_watch  # noqa: E402
from ledger import Ledger  # noqa: E402

FOLLOW_UP_LIMIT = 150
HEAD_WAIT = 120
DRAFT_LAG = 120  # GitHub may still answer "draft" this long after `gh pr ready`
PUT_BACK = "put back in draft"
LABEL_TRIES = 10  # then the repo most likely has no such label
UNKNOWN_PASS = 60  # one poll of the watchdog
GIT_TIMEOUT = 60
SKIPPED = ("*.md", "*.lock", "lock.json", "*[-.]lock.json", "lock.yaml", "*[-.]lock.yaml", "*_snapshot.json", "*.snap")
SETTLED = ("answered", "done", "dropped")
READY_LABEL = "ready for review"
FIXING_LABEL = "step: fixing review"
FAILURES = (RuntimeError, ValueError, KeyError, OSError, subprocess.TimeoutExpired)


def blocker(pr, rec, open_question_ids, open_pr_numbers, covered):
    """The one thing that keeps this PR from being ready, or "ready"."""
    held_by = rec.get("held_by")
    if pr["mergeable"] == "CONFLICTING":
        return "conflict"
    if pr["checks"] in ("FAILURE", "ERROR"):
        return "checks failing"
    if not rec.get("reviewed") or not covered:
        return "needs review"
    if held_by in open_pr_numbers:
        return "held by #%s" % held_by
    if held_by in open_question_ids:
        return "held by question %s" % held_by
    if pr["mergeable"] != "MERGEABLE" or pr["checks"] not in ("SUCCESS", "NONE"):
        return "checks running"
    return "ready"


def _git(cwd, *args, data=None):
    """Run git and return the completed process. Output is bytes: paths and patches are not all UTF-8."""
    # A color setting of the user's would end up inside the patches and lists that are parsed here.
    options = ("-c", "diff.relative=false", "-c", "color.ui=false", "-c", "color.diff=false")
    return subprocess.run(["git", "-C", cwd, *options, *args], input=data,
                          capture_output=True, timeout=GIT_TIMEOUT,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def _out(cwd, *args, data=None):
    p = _git(cwd, *args, data=data)
    if p.returncode != 0:
        raise RuntimeError("git %s failed" % args[0])
    return p.stdout


def _changed_lines(root, reviewed, head, base_ref):
    """Lines of code changed by the commits after `reviewed` that are not on the base branch.

    None when they cannot be counted: a binary file changed, or an octopus merge."""
    span = ("%s..%s" % (reviewed, head), "--not", base_ref, "--")
    if _out(root, "rev-list", "--min-parents=3", *span):
        return None  # --remerge-diff shows nothing for an octopus merge
    # The attributes come from the base branch: with its own, a PR could mark its code as generated, or
    # hide a dropped change of the base in a merge (`-merge`).
    attributes = "--attr-source=%s" % base_ref
    stat = (attributes, "log", "--no-show-signature", "--no-renames", "--no-textconv", "--no-ext-diff", "--format=",
            "--numstat", "-z")
    # A merge commit counts only for what was written by hand on top of git's own merge.
    out = _out(root, *stat, "--no-merges", *span) + _out(root, *stat, "--merges", "--remerge-diff", *span)
    changes = []
    for record in out.split(b"\0"):
        record = record.lstrip(b"\n")
        if record:
            added, deleted, path = record.split(b"\t", 2)
            name = os.path.basename(os.fsdecode(path))
            if not any(fnmatch.fnmatchcase(name, pattern) for pattern in SKIPPED):
                changes.append((added, deleted, path))
    if not changes:
        return 0
    fields = _out(root, attributes, "check-attr", "-z", "--stdin", "linguist-generated",
                  data=b"".join(path + b"\0" for _, _, path in changes)).split(b"\0")
    generated = {fields[i] for i in range(0, len(fields) - 2, 3) if fields[i + 2] in (b"set", b"true")}
    total = 0
    for added, deleted, path in changes:
        if path in generated:
            continue
        if added == b"-":
            return None
        total += int(added) + int(deleted)
    return total


def _patch_id(root, base_ref, commit):
    """The id of the whole diff of `commit` against the base, or "" for an empty diff."""
    patch = _out(root, "diff", "--no-textconv", "--no-ext-diff", "--full-index", "--binary",
                 "%s...%s" % (base_ref, commit), "--")
    # --verbatim is --stable that also keeps whitespace, which changes what code does.
    found = _out(root, "patch-id", "--verbatim", data=patch).split()
    return found[0] if found else ""


def _is_on_base(root, base_ref, commit):
    """True when the base branch already has the content of `commit`, as after a squash merge.

    Not found when the base changed the same lines later. A git failure raises."""
    p = _git(root, "--attr-source=%s" % base_ref, "merge-tree", "--write-tree", base_ref, commit)
    if p.returncode == 1 and p.stdout:  # without output it is a missing commit or ref
        return False  # a conflict; its tree can equal the base's, which keeps its own binary or `-merge` file
    if p.returncode != 0:
        raise RuntimeError("git merge-tree failed")
    return p.stdout.strip() == _out(root, "rev-parse", "%s^{tree}" % base_ref).strip()


def review_covers(cwd, reviewed, head, base):
    """True when the review of `reviewed` still stands for `head`, None when git could not tell."""
    if reviewed == head:
        return True
    try:
        root = os.fsdecode(_out(cwd, "rev-parse", "--show-toplevel").rstrip(b"\n"))
        base_ref = "refs/remotes/origin/%s" % base
        # A commit of the base branch is not a review of this PR.
        on_base = _git(root, "merge-base", "--is-ancestor", reviewed, base_ref).returncode
        if on_base != 1:
            return False if on_base == 0 else None
        ancestor = _git(root, "merge-base", "--is-ancestor", reviewed, head).returncode
        if ancestor == 0:
            if _is_on_base(root, base_ref, reviewed):
                return False  # the review of a merged PR does not start a follow-up
            total = _changed_lines(root, reviewed, head, base_ref)
            return total is not None and total < FOLLOW_UP_LIMIT
        if ancestor != 1:
            return None
        before = _patch_id(root, base_ref, reviewed)
        return bool(before) and before == _patch_id(root, base_ref, head)
    except FAILURES:
        return None


def _has(cwd, commit):
    return _git(cwd, "cat-file", "-e", "%s^{commit}" % commit).returncode == 0


def _fetch(cwd, refspec):
    """Fetch one ref from origin. No local branch, index or checkout changes."""
    _out(cwd, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "origin", refspec)


def _fetch_head(cwd, number):
    _fetch(cwd, "refs/pull/%d/head" % number)


def _fetch_base(cwd, base):
    _fetch(cwd, "+refs/heads/%s:refs/remotes/origin/%s" % (base, base))


def _fetch_for_review(cwd, led, pr, rec):
    """Get the PR head and the base branch when one of them is new. False, and a printed line, on a failure."""
    number, head = pr["number"], pr["sha"]
    pair = [head, pr["base_sha"]]
    try:
        have_head = _has(cwd, head)
        if have_head and rec.get("fetched") == pair:
            return True
        if not have_head:
            _fetch_head(cwd, number)
        # Every new head or base: a merge in the head may bring base commits that are not here yet.
        _fetch_base(cwd, pr["base"])
        led.set_pr(number, fetched=pair)
    except FAILURES as e:
        print("pr_ready: #%d: %s" % (number, e), file=sys.stderr)
        return False
    return True


def _current_hold(slug, led, number, prs):
    """The PR's record as it is now, the PR numbers and the question ids that hold it, and False
    when the held PR could not be read.

    Reading the held PR takes a while, so the answer counts only while the hold is unchanged."""
    while True:
        held_by = led.pr(number).get("held_by")
        pr_numbers, question_ids, is_read = set(), set(), True
        if isinstance(held_by, str):
            settled = {i["id"] for i in led.find([]) if i["kind"] == "question" and i["status"] in SETTLED}
            question_ids = {held_by} - settled
        elif held_by in prs:
            pr_numbers = {held_by}
        elif held_by is not None:
            try:
                state = pr_watch.fetch(slug, [held_by])[held_by]["state"]
            except FAILURES as e:
                print("pr_ready: #%d stays held, #%d could not be read: %s" % (number, held_by, e), file=sys.stderr)
                state, is_read = None, False
            if state == "MERGED":
                led.clear_pr(number, "held_by", held_by)  # for good, so a later failed read cannot bring it back
                continue
            if state != "CLOSED":
                pr_numbers = {held_by}
        rec = led.pr(number)
        if rec.get("held_by") == held_by:
            return rec, pr_numbers, question_ids, is_read


def saved_path(cwd):
    """Where the rows of the repo at cwd are saved."""
    return os.path.join(orch_state.state_dir(), "pr-rows", orch_state.project_slug(cwd) + ".json")


def _save(cwd, rows, now):
    try:
        orch_state.write_json_atomic(saved_path(cwd), {"at": now, "rows": rows})
    except OSError as e:
        print("pr_ready: the rows were not saved: %s" % e, file=sys.stderr)


def saved_rows(cwd, now, max_age):
    """The rows of the last refresh when they are younger than max_age seconds, else None."""
    try:
        with open(saved_path(cwd), encoding="utf-8") as f:
            saved = json.load(f)
        return saved["rows"] if 0 <= now - saved["at"] < max_age else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _forget_rows(cwd):
    try:
        os.remove(saved_path(cwd))
    except FileNotFoundError:
        pass
    except OSError as e:
        print("pr_ready: the saved rows were not removed: %s" % e, file=sys.stderr)


def refresh(cwd, slug, now, prs=None, marks_blocked=True):
    """One row per open PR of the user, from live data. A failed `gh` search raises.

    `prs` is the answer of pr_watch.fetch(slug, []) when the caller already has it.
    A row is {number, title, url, blocker, since, risk, draft}, plus what promote() checks.
    `undone` is true for a draft that was already marked ready, at any head: promote() leaves it.
    The record of a PR out of draft gets `was_blocked` when something is wrong with it, for
    ready_again(). `status` runs without the watchdog's lock, so its answer can be older than a repair
    that was already reported: it passes marks_blocked=False. "checks running" is not wrong, and
    neither is a review or a hold that could not be read."""
    cwd = os.path.abspath(cwd)
    prs = pr_watch.fetch(slug, []) if prs is None else prs
    led = Ledger(cwd)
    rows = []
    for number in sorted(prs):
        pr, rec = prs[number], led.pr(number)
        head, reviewed = pr["sha"], rec.get("reviewed")
        covered, is_judged = False, True
        if reviewed:
            fetched = reviewed == head or _fetch_for_review(cwd, led, pr, rec)
            covered = review_covers(cwd, reviewed, head, pr["base"])
            # A git failure that repeats is no bad read: a git that is too old never judges it.
            is_judged = fetched and (covered is not None or rec.get("blocker") == "needs review")
        # Last, because it reads the record the row is made from.
        rec, held_prs, held_questions, is_hold_read = _current_hold(slug, led, number, prs)
        covered = covered and rec.get("reviewed") == reviewed
        mergeable, known = pr["mergeable"], rec.get("mergeable")
        if mergeable == "UNKNOWN":
            # GitHub is still computing it: the last known value of this head stands.
            if known and known[0] == head:
                mergeable = known[1]
        else:
            known = [head, mergeable]
        head_since = rec["head_since"] if rec.get("head") == head else now
        word = blocker({**pr, "mergeable": mergeable}, rec, held_questions, held_prs, covered)
        # Ready needs a live MERGEABLE. On a new head CI may not have registered all of its checks yet.
        if word == "ready" and (pr["mergeable"] != "MERGEABLE" or now - head_since < HEAD_WAIT):
            word = "checks running"
        found = {}
        undone = pr["draft"] and bool(rec.get("promoted"))
        if undone and word not in ("conflict", "checks failing") and now - rec.get("promoted_at", 0) >= DRAFT_LAG:
            word = PUT_BACK
        elif not pr["draft"]:
            is_known = is_judged if word == "needs review" else is_hold_read or not word.startswith("held by")
            if marks_blocked and word not in ("ready", "checks running") and is_known:
                found["was_blocked"] = True
            # GitHub can answer late: right after an undo, "out of draft" is an old answer.
            is_old = now - rec.get("undone_at", 0) < DRAFT_LAG
            if rec.get("reviewed") and not rec.get("promoted") and not is_old:
                found.update(promoted=head, promoted_at=0)  # out of draft by another way: also kept if put back
        since = rec["since"] if rec.get("blocker") == word else now
        led.set_pr(number, blocker=word, since=since, head=head, head_since=head_since, mergeable=known, **found)
        rows.append({"number": number, "title": pr["title"], "url": pr["url"], "blocker": word, "since": since,
                     "risk": rec.get("risk"), "draft": pr["draft"], "head": head, "slug": slug, "cwd": cwd,
                     "reviewed": reviewed, "held_by": rec.get("held_by"),
                     "undone": undone,
                     "unknown": pr["mergeable"] == "UNKNOWN"})
    _save(cwd, rows, now)
    return rows


def _changed(rec, row):
    """True when the record no longer allows what the row says: no review, another one, or a new hold."""
    return (not rec.get("reviewed") or rec["reviewed"] != row["reviewed"]
            or rec.get("held_by") not in (None, row["held_by"]))


def _live(row, draft):
    """The PR from GitHub when it is still what the row describes, else None."""
    pr = pr_watch.fetch(row["slug"], [row["number"]])[row["number"]]
    if (pr["state"] == "OPEN" and pr["draft"] == draft and pr["sha"] == row["head"]
            and pr["mergeable"] == "MERGEABLE" and pr["checks"] in ("SUCCESS", "NONE")):
        return pr
    return None


def _relabel(slug, pr, label):
    """Make `label` the PR's only workflow label: drop the other `step:` labels and `ready for review`."""
    args = ["pr", "edit", str(pr["number"]), "-R", slug, "--add-label", label]
    for old in pr["labels"]:
        if old != label and (old.startswith("step:") or old == READY_LABEL):
            args += ["--remove-label", old]
    pr_watch.gh(args)


def _count_label_try(led, number):
    """Count a failed try in the marker, and drop the marker after the last one."""
    marker = led.pr(number).get("pending_label")
    if marker:
        tries = marker.get("tries", 0) + 1
        led.set_pr(number, pending_label=dict(marker, tries=tries) if tries < LABEL_TRIES else None)


def _label(row, led, pr):
    """Set the ready label. The marker stays when that fails, so a later pass tries again.

    False when a rework came meanwhile: the PR is a draft again and gets the label of a rework."""
    number, slug = row["number"], row["slug"]
    try:
        _relabel(slug, pr, READY_LABEL)
        led.set_pr(number, pending_label=None)
    except FAILURES as e:
        print("pr_ready: #%d is ready, but its label was not set: %s" % (number, e), file=sys.stderr)
        with contextlib.suppress(*FAILURES):
            _count_label_try(led, number)
    try:
        if led.pr(number).get("reviewed"):
            return True
    except FAILURES as e:
        print("pr_ready: #%d: %s" % (number, e), file=sys.stderr)
        return True  # its marks are already cleared, so unsaid now is unsaid forever
    try:
        _relabel(slug, pr_watch.fetch(slug, [number])[number], FIXING_LABEL)
    except FAILURES as e:
        print("pr_ready: #%d was reworked, but its labels were not changed: %s" % (number, e), file=sys.stderr)
    return False


def label_is_missing(row):
    """True when a PR that was just announced still waits for its ready label."""
    return bool(Ledger(row["cwd"]).pr(row["number"]).get("pending_label"))


def _mark_ready(row, led, now):
    """Take a draft out of draft. True when it left draft and stays out."""
    number = row["number"]
    pr = _live(row, draft=True)
    if pr is None:
        return False
    # The ledger is read last, in the same locked step that stores the marker. The marker goes in before
    # the call: `gh` can succeed on GitHub and still time out here.
    rec = led.set_pr(number, pending_label={"reported": False})
    # `promoted` stays until the next `reviewed`: someone put the PR back in draft.
    if _changed(rec, row) or rec.get("promoted"):
        led.set_pr(number, pending_label=None)
        return False
    failed = None
    try:
        pr_watch.gh(["pr", "ready", str(number), "-R", row["slug"]])
    except FAILURES as e:
        failed = e
    # A rework or a new hold may have arrived while `gh` ran.
    if _changed(led.pr(number), row):
        try:
            pr_watch.gh(["pr", "ready", str(number), "--undo", "-R", row["slug"]])
        except FAILURES as e:
            # The marker stays: the PR is out of draft and still needs its label when the hold ends.
            print("pr_ready: #%d was reworked or held while it was marked ready, and the undo failed; "
                  "put it back in draft by hand. When it may be marked ready again, run "
                  "`reviewed %d --head <sha>`, or it stays a draft: %s" % (number, number, e), file=sys.stderr)
        else:
            led.set_pr(number, pending_label=None, undone_at=now)
        return False
    if failed:
        failed.from_ready_call = True
        raise failed
    try:
        led.set_pr(number, promoted=row["head"], promoted_at=now, was_blocked=None, pending_label={"reported": True})
    except FAILURES as e:
        # The marker still says "not reported", so a later pass reports it: said now, it would be said twice.
        print("pr_ready: #%d is ready, but it is reported later: %s" % (number, e), file=sys.stderr)
        return False
    return _label(row, led, pr)


def _finish_label(row, led, now):
    """Retry the label of a PR that left draft. True when that PR was never reported as promoted."""
    number = row["number"]
    if not led.pr(number).get("pending_label"):
        return False
    pr = _live(row, draft=False)
    rec = led.pr(number)
    marker = rec.get("pending_label")
    if pr is None or not marker or _changed(rec, row):
        return False
    if not marker["reported"]:
        led.set_pr(number, promoted=row["head"], promoted_at=now, was_blocked=None, pending_label={"reported": True})
    return _label(row, led, pr) and not marker["reported"]


def ready_again(rows):
    """The PRs out of draft that were blocked and are ready now, each one once. Sets their ready label.

    The mark is in the ledger, so neither a restart nor another session says it twice."""
    again = []
    for row in rows:
        number = row["number"]
        if row["draft"] or row["blocker"] != "ready":
            continue
        try:
            led = Ledger(row["cwd"])
            if not led.pr(number).get("was_blocked"):
                continue
            pr = _live(row, draft=False)
            if pr is None or _changed(led.pr(number), row):
                continue
            led.set_pr(number, was_blocked=None, pending_label={"reported": True})
            if _label(row, led, pr):
                again.append(number)
        except FAILURES as e:
            print("pr_ready: #%d is ready again, but it could not be read: %s" % (number, e), file=sys.stderr)
    return again


def _note_attempt(row, now, error=None, done=False):
    """Keep in the PR's record since when this head could not be marked ready, or forget it when done.

    `called` says that `gh pr ready` itself ran and failed."""
    try:
        led = Ledger(row["cwd"])
        old = led.pr(row["number"]).get("promote_failed")
        if done:
            if old:
                led.set_pr(row["number"], promote_failed=None)
            return
        if not old or old["head"] != row["head"]:
            old = {"head": row["head"], "at": now, "called": False, "error": None}
        old["unknown"] = False
        called = bool(getattr(error, "from_ready_call", False))
        if error is not None and (called or not old["called"]):
            old["error"] = " ".join(str(error).split())[:200]
        old["called"] = old["called"] or called
        led.set_pr(row["number"], promote_failed=old)
    except FAILURES as e:
        print("pr_ready: #%d: %s" % (row["number"], e), file=sys.stderr)


def _forget_attempt(row, now):
    """A PR that is not a ready draft starts over: the next failure is a first one.

    One pass of UNKNOWN mergeable, which turns a ready row into "checks running", keeps it. `unknown` is
    the time of the first such read, because each session of the repo makes its own pass."""
    try:
        led = Ledger(row["cwd"])
        old = led.pr(row["number"]).get("promote_failed")
        if not old:
            return
        since = old.get("unknown") or now
        kept = (row["draft"] and row["unknown"] and row["blocker"] == "checks running"
                and old["head"] == row["head"] and now - since < UNKNOWN_PASS)
        led.set_pr(row["number"], promote_failed=dict(old, unknown=since) if kept else None)
    except FAILURES as e:
        print("pr_ready: #%d: %s" % (row["number"], e), file=sys.stderr)


def promote(rows, now=None):
    """Mark each ready draft as ready for review, and finish labels that failed before.

    Returns the numbers that left draft, each one once."""
    now = time.time() if now is None else now
    promoted = []
    for row in rows:
        if row["blocker"] != "ready" or not row["draft"]:
            _forget_attempt(row, now)
        if row["blocker"] != "ready":
            continue
        step = _mark_ready if row["draft"] else _finish_label
        try:
            done = step(row, Ledger(row["cwd"]), now)
            if done:
                promoted.append(row["number"])
                _forget_rows(row["cwd"])  # they still say draft
            if done or row["draft"]:
                _note_attempt(row, now, done=done)
        except FAILURES as e:
            print("pr_ready: #%d was not marked ready: %s" % (row["number"], e), file=sys.stderr)
            if row["draft"]:
                _note_attempt(row, now, error=e)
    return promoted


def _age(seconds):
    minutes = int(max(0, seconds) // 60)
    if minutes < 60:
        return "%dm" % minutes
    return "%dh" % (minutes // 60) if minutes < 48 * 60 else "%dd" % (minutes // (24 * 60))


def line(row, now):
    text = "#%d %s (%s) %s%s %s" % (row["number"], row["blocker"], _age(now - row["since"]),
                                    "draft " if row["draft"] else "", " ".join(row["title"].split()), row["url"])
    return text + (" risk: %s" % " ".join(row["risk"].split()) if row["risk"] else "")


def _own_commit(cwd, number, sha):
    """The full SHA of `sha` when it is the PR's head or one of its commits that are not on the base."""
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
        raise ValueError("--head takes a commit SHA, not %r" % sha)
    try:
        slug = pr_watch.repo_slug(None)
        pr = pr_watch.fetch(slug, [number])[number]
        head, base = pr["sha"], pr["base"]
        if not _has(cwd, head):
            _fetch_head(cwd, number)
        p = _git(cwd, "rev-parse", "--verify", "--quiet", "%s^{commit}" % sha)
        if p.returncode != 0:
            raise ValueError("%s is not a commit in this repo" % sha)
        full = p.stdout.decode().strip()
        if full == head:
            return full
        _fetch_base(cwd, base)
        in_pr = _git(cwd, "merge-base", "--is-ancestor", full, head).returncode
        on_base = _git(cwd, "merge-base", "--is-ancestor", full, "refs/remotes/origin/%s" % base).returncode
    except (RuntimeError, json.JSONDecodeError, KeyError, OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError("#%d could not be read (%s), so nothing was recorded; "
                           "check gh and the network, then run `reviewed` again" % (number, e))
    if in_pr != 0 or on_base != 1:
        raise ValueError("%s is not the head of #%d or one of its own commits; push the branch, "
                         "or give the head that was reviewed (%s)" % (sha, number, head))
    return full


def _reviewed(cwd, led, args):
    full = _own_commit(cwd, args.number, args.head)
    led.set_pr(args.number, reviewed=full, ever_reviewed=True, risk=args.risk or None, promoted=None,
               promoted_at=None, promote_failed=None, told_draft=None)


def _rework(led, number):
    # The review goes first: if gh then fails, the PR still cannot be promoted.
    led.set_pr(number, reviewed=None, risk=None, promoted=None, promoted_at=None, pending_label=None,
               promote_failed=None, told_draft=None, was_blocked=None)
    pr_watch.gh(["pr", "ready", str(number), "--undo"])
    try:
        slug = pr_watch.repo_slug(None)
        _relabel(slug, pr_watch.fetch(slug, [number])[number], FIXING_LABEL)
    except FAILURES as e:
        print("pr_ready: #%d is back in draft, but its labels were not changed (%s). If the repo has no label "
              "\"%s\", create it. Then run `rework %d` again" % (number, e, FIXING_LABEL, number), file=sys.stderr)


def _check_is_pr(number):
    """Refuse a number that GitHub says is no PR. When it cannot say, the hold is the safe side."""
    try:
        pr_watch.fetch(pr_watch.repo_slug(None), [number])
    except FAILURES as e:
        if "Could not resolve to a PullRequest" in str(e):
            raise ValueError("#%d is not a pull request of this repo" % number)
        print("pr_ready: #%d could not be checked, and the hold is set: %s" % (number, e), file=sys.stderr)


def _hold(led, args):
    if args.after.lower() == "none":
        led.set_pr(args.number, held_by=None)
        return
    question = re.fullmatch(r"[Qq]-\d+", args.after)
    if question:
        held_by = args.after.upper()
        if held_by not in {i["id"] for i in led.find([]) if i["kind"] == "question"}:
            raise ValueError("no question %s in the ledger" % held_by)
    else:
        match = re.fullmatch(r"#?(\d+)", args.after)
        held_by = int(match.group(1)) if match else 0
        if held_by in (0, args.number):
            raise ValueError("--after takes another PR number, a question id or none, not %r" % args.after)
        _check_is_pr(held_by)
    led.set_pr(args.number, held_by=held_by)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    status = sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    status.add_argument("--max-age", type=float, metavar="SECONDS")
    reviewed = sub.add_parser("reviewed")
    reviewed.add_argument("number", type=int)
    reviewed.add_argument("--head", required=True)
    reviewed.add_argument("--risk")
    hold = sub.add_parser("hold")
    hold.add_argument("number", type=int)
    hold.add_argument("--after", required=True, metavar="PR|Q-ID|none")
    sub.add_parser("rework").add_argument("number", type=int)
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    cwd = os.getcwd()
    try:
        if args.cmd == "status":
            now = time.time()
            rows = None if args.max_age is None else saved_rows(cwd, now, args.max_age)
            if rows is None:
                rows = refresh(cwd, pr_watch.repo_slug(None), now, marks_blocked=False)
            if args.json:
                print(json.dumps(rows))
            else:
                for row in rows:
                    print(line(row, now))
                if not rows:
                    print("no open pull requests")
            return 0
        led = Ledger(cwd)
        try:
            if args.cmd == "reviewed":
                _reviewed(cwd, led, args)
            elif args.cmd == "hold":
                _hold(led, args)
            else:
                _rework(led, args.number)
        finally:
            _forget_rows(cwd)  # also after a failure: rework clears the review before gh runs
    except ValueError as e:
        # A gh answer that is not JSON is a ValueError too, but not bad usage.
        print("pr_ready: %s" % e, file=sys.stderr)
        return 1 if args.cmd == "status" else 2
    except FAILURES as e:
        print("pr_ready: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
