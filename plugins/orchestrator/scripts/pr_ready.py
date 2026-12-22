#!/usr/bin/env python3
"""Give each open PR of the user one blocker, and take reviewed PRs out of draft.

Usage: python3 -I pr_ready.py status [--json]
       python3 -I pr_ready.py reviewed N --head SHA [--risk TEXT]
       python3 -I pr_ready.py hold N --after PR|Q-ID|none
       python3 -I pr_ready.py rework N

The blocker is the first of: conflict, checks failing, needs review, held by #N,
held by question Q-N, checks running; else ready. A PR is not ready until its head
has been seen for 120 s. `reviewed` records a full review
of one commit. Later commits keep that review while they change fewer than 150
lines of code. `rework` clears the review, puts the PR back in draft and labels it
`step: fixing review`. `hold N --after none` removes a hold.

`status` changes nothing on GitHub. It writes the ledger, and for a reviewed PR it
may fetch commits (never a local branch, the index or the checkout). Promotion is
`promote()`, which only other scripts call.

Exit codes: 0 done, 1 gh, git or the ledger failed, 2 bad usage.
"""

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pr_watch  # noqa: E402
from ledger import Ledger  # noqa: E402

FOLLOW_UP_LIMIT = 150
HEAD_WAIT = 120
GIT_TIMEOUT = 60
SKIPPED = ("*.md", "*.lock", "*lock.json", "*lock.yaml", "*_snapshot.json", "*.snap")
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
    return subprocess.run(["git", "-C", cwd, "-c", "diff.relative=false", *args], input=data,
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
    stat = ("log", "--no-show-signature", "--no-renames", "--no-textconv", "--no-ext-diff", "--format=",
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
    # The attributes come from the base branch, so a PR cannot mark its own code as generated.
    fields = _out(root, "check-attr", "--source=%s" % base_ref, "-z", "--stdin", "linguist-generated",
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


def review_covers(cwd, reviewed, head, base):
    """True when the review of `reviewed` still stands for `head`. Any git failure is False."""
    if reviewed == head:
        return True
    try:
        root = os.fsdecode(_out(cwd, "rev-parse", "--show-toplevel").rstrip(b"\n"))
        base_ref = "refs/remotes/origin/%s" % base
        ancestor = _git(root, "merge-base", "--is-ancestor", reviewed, head).returncode
        if ancestor == 0:
            total = _changed_lines(root, reviewed, head, base_ref)
            return total is not None and total < FOLLOW_UP_LIMIT
        if ancestor != 1:
            return False
        before = _patch_id(root, base_ref, reviewed)
        return bool(before) and before == _patch_id(root, base_ref, head)
    except FAILURES:
        return False


def _has(cwd, commit):
    return _git(cwd, "cat-file", "-e", "%s^{commit}" % commit).returncode == 0


def _fetch_for_review(cwd, led, pr, rec):
    """Get the PR head and the base branch when one of them is new. Failures only print."""
    number, head, base = pr["number"], pr["sha"], pr["base"]
    pair = [head, pr["base_sha"]]
    try:
        have_head = _has(cwd, head)
        if have_head and rec.get("fetched") == pair:
            return
        options = ("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "origin")
        if not have_head:
            _out(cwd, *options, "refs/pull/%d/head" % number)
        # Every new head or base: a merge in the head may bring base commits that are not here yet.
        _out(cwd, *options, "+refs/heads/%s:refs/remotes/origin/%s" % (base, base))
        led.set_pr(number, fetched=pair)
    except FAILURES as e:
        print("pr_ready: #%d: %s" % (number, e), file=sys.stderr)


def _open_holds(slug, led, prs):
    """The PR numbers and question ids that still hold something."""
    pr_numbers, question_ids = set(prs), set()
    settled = {i["id"] for i in led.find([]) if i["kind"] == "question" and i["status"] in SETTLED}
    for number in prs:
        held_by = led.pr(number).get("held_by")
        if isinstance(held_by, str) and held_by not in settled:
            question_ids.add(held_by)
        elif isinstance(held_by, int) and held_by not in pr_numbers:
            try:
                state = pr_watch.fetch(slug, [held_by])[held_by]["state"]
            except FAILURES as e:
                print("pr_ready: #%d stays held, #%d could not be read: %s" % (number, held_by, e), file=sys.stderr)
                state = None
            if state == "MERGED":
                led.set_pr(number, held_by=None)  # for good, so a later failed read cannot bring it back
            elif state != "CLOSED":
                pr_numbers.add(held_by)
    return pr_numbers, question_ids


def refresh(cwd, slug, now):
    """One row per open PR of the user, from live data. A failed `gh` search raises.

    A row is {number, title, url, blocker, since, risk, draft}, plus what promote() checks."""
    cwd = os.path.abspath(cwd)
    prs = pr_watch.fetch(slug, [])
    led = Ledger(cwd)
    open_numbers, open_questions = _open_holds(slug, led, prs)
    rows = []
    for number in sorted(prs):
        pr, rec = prs[number], led.pr(number)
        head, reviewed = pr["sha"], rec.get("reviewed")
        covered = False
        if reviewed:
            if reviewed != head:
                _fetch_for_review(cwd, led, pr, rec)
            covered = review_covers(cwd, reviewed, head, pr["base"])
        head_since = rec["head_since"] if rec.get("head") == head else now
        word = blocker(pr, rec, open_questions, open_numbers, covered)
        # On a new head CI may not have registered all of its checks yet.
        if word == "ready" and now - head_since < HEAD_WAIT:
            word = "checks running"
        since = rec["since"] if rec.get("blocker") == word else now
        led.set_pr(number, blocker=word, since=since, head=head, head_since=head_since)
        rows.append({"number": number, "title": pr["title"], "url": pr["url"], "blocker": word, "since": since,
                     "risk": rec.get("risk"), "draft": pr["draft"], "head": head, "slug": slug, "cwd": cwd,
                     "reviewed": reviewed, "held_by": rec.get("held_by")})
    return rows


def _still_ready(row, led):
    """The live PR when nothing changed since the row was made, else None."""
    number = row["number"]
    rec = led.pr(number)
    # `promoted` is the head this code already marked ready: someone put it back in draft.
    if (not rec.get("reviewed") or rec["reviewed"] != row["reviewed"] or rec.get("held_by") != row["held_by"]
            or rec.get("promoted") == row["head"]):
        return None
    pr = pr_watch.fetch(row["slug"], [number])[number]
    if (pr["state"] == "OPEN" and pr["draft"] and pr["sha"] == row["head"] and pr["mergeable"] == "MERGEABLE"
            and pr["checks"] in ("SUCCESS", "NONE")):
        return pr
    return None


def _relabel(slug, pr, label):
    """Make `label` the PR's only workflow label: drop the other `step:` labels and `ready for review`."""
    args = ["pr", "edit", str(pr["number"]), "-R", slug, "--add-label", label]
    for old in pr["labels"]:
        if old != label and (old.startswith("step:") or old == READY_LABEL):
            args += ["--remove-label", old]
    pr_watch.gh(args)


def promote(rows):
    """Mark each ready draft as ready for review. Returns the numbers that left draft."""
    promoted = []
    for row in rows:
        if not (row["draft"] and row["blocker"] == "ready"):
            continue
        number = row["number"]
        try:
            led = Ledger(row["cwd"])
            pr = _still_ready(row, led)
            if pr is None:
                continue
            pr_watch.gh(["pr", "ready", str(number), "-R", row["slug"]])
        except FAILURES as e:
            print("pr_ready: #%d was not marked ready: %s" % (number, e), file=sys.stderr)
            continue
        promoted.append(number)
        for step in (lambda: led.set_pr(number, promoted=row["head"]), lambda: _relabel(row["slug"], pr, READY_LABEL)):
            try:
                step()
            except FAILURES as e:
                print("pr_ready: #%d is ready, but: %s" % (number, e), file=sys.stderr)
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


def _reviewed(cwd, led, args):
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", args.head):
        raise ValueError("--head takes a commit SHA, not %r" % args.head)
    p = _git(cwd, "rev-parse", "--verify", "--quiet", "%s^{commit}" % args.head)
    if p.returncode != 0:
        raise ValueError("%s is not a commit in this repo" % args.head)
    led.set_pr(args.number, reviewed=p.stdout.decode().strip(), risk=args.risk or None, promoted=None)


def _rework(led, number):
    # The review goes first: if gh then fails, the PR still cannot be promoted.
    led.set_pr(number, reviewed=None, risk=None, promoted=None)
    pr_watch.gh(["pr", "ready", str(number), "--undo"])
    try:
        slug = pr_watch.repo_slug(None)
        _relabel(slug, pr_watch.fetch(slug, [number])[number], FIXING_LABEL)
    except FAILURES as e:
        print("pr_ready: #%d is back in draft, but its labels were not changed: %s" % (number, e), file=sys.stderr)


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
    led.set_pr(args.number, held_by=held_by)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").add_argument("--json", action="store_true")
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
            rows = refresh(cwd, pr_watch.repo_slug(None), now)
            if args.json:
                print(json.dumps(rows))
            else:
                for row in rows:
                    print(line(row, now))
                if not rows:
                    print("no open pull requests")
            return 0
        led = Ledger(cwd)
        if args.cmd == "reviewed":
            _reviewed(cwd, led, args)
        elif args.cmd == "hold":
            _hold(led, args)
        else:
            _rework(led, args.number)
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
