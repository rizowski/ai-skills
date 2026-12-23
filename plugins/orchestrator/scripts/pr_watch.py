#!/usr/bin/env python3
"""Watch pull requests with one GraphQL query, and wake only on a change.

Usage: python3 -I pr_watch.py [--snapshot] [--interval SECONDS] [--timeout SECONDS]
                              [--repo OWNER/NAME] [NUMBER ...]

With no numbers it watches every open PR of the current user (author:@me) in
the repo of the current folder. One `gh api graphql` call reads them all.

--snapshot prints one compact line per PR and exits 0.

Watch mode takes a first snapshot as the baseline, then polls every
--interval seconds (default 60). When a poll finds changes against the baseline it
prints one line per change found in that poll (highest priority first) and exits with
the code of the first line. Read every line after a wake: a green-checks line (18)
may stand under a higher one. Start it with run_in_background so the
session wakes only on a change.

Exit codes:
  0   snapshot printed (also: no PRs to watch)
  2   bad usage
  3   --timeout passed with no change (it may overshoot by a few seconds at most)
  4   gh failed 3 times in a row
  10  a check failed (rollup became FAILURE or ERROR)
  11  a review, a comment or a new unresolved thread arrived, or the review
      decision changed
  12  a merge conflict appeared
  13  a PR merged
  14  a PR closed without merging
  15  the review decision changed in another way: an approval was dismissed, or the
      decision fell back to REVIEW_REQUIRED or none
  16  a draft PR became ready for review
  17  a new head commit (a push)
  18  every check passes on the current head (the rollup became SUCCESS)
Every code compares a poll with the poll before it (the baseline rolls forward on each
poll), so a failure that recovers and fails again is seen twice. A `mergeable` of UNKNOWN
(GitHub is still computing it) is no news: the last known value stays in the baseline, so
a standing conflict does not fire 12 again.
When every watched PR is already merged or closed at the baseline, it exits at once with
13 (a PR merged) or 14, and says so. Every failure goes to stderr. When the search of
open PRs hits its cap of 50, it warns on stderr (pass numbers to watch more).
When several things change at once, every one is printed, in this order, and the first
code of this list is the exit code: 13, 14, 12, 10, 11, 15, 16, 17, 18.
"""

import argparse
import json
import subprocess
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orch_state  # noqa: E402

FIELDS = """
number title url state isDraft mergeable reviewDecision headRefOid baseRefName baseRefOid
labels(first: 20) { nodes { name } }
comments(last: 1) { totalCount nodes { viewerDidAuthor } }
reviews(last: 1) { totalCount nodes { viewerDidAuthor } }
reviewThreads(first: 100) { nodes { isResolved } }
commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
"""

SEARCH_CAP = 50
GH_TIMEOUT = 30

QUERY_OPEN = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: %d) { nodes { ... on PullRequest { %s } } }
}
""" % (SEARCH_CAP, FIELDS)


def query_numbers(numbers):
    parts = [f"p{n}: pullRequest(number: {int(n)}) {{ {FIELDS} }}" for n in numbers]
    return "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { %s } }" % " ".join(parts)


def gh(args, timeout=None):
    return orch_state.gh(args, timeout or GH_TIMEOUT)


def repo_slug(explicit):
    return orch_state.repo_slug(explicit, gh)


def fetch(slug, numbers, timeout=None):
    """Run the query and return normalized PRs keyed by number."""
    owner, name = slug.split("/", 1)
    if numbers:
        # -f sends strings; -F would turn an all-digit owner or name into a number
        out = gh(["api", "graphql", "-f", f"owner={owner}", "-f", f"name={name}",
                  "-f", f"query={query_numbers(numbers)}"], timeout)
    else:
        out = gh(["api", "graphql", "-f", f"query={QUERY_OPEN}", "-f", f"q=repo:{slug} is:pr is:open author:@me"], timeout)
    return parse(json.loads(out))


QUERY_THREADS = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    reviewThreads(last: 100) { nodes { id isResolved comments(last: 1) { nodes { id viewerDidAuthor } } } } } }
}
"""


def thread_heads(slug, number, timeout=None):
    """{thread id: (id of its latest comment, that comment is by the viewer, resolved)}. Asked only when
    a count moved: the threads of every PR in every poll would cost far more of the rate limit."""
    owner, name = slug.split("/", 1)
    out = gh(["api", "graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={int(number)}",
              "-f", f"query={QUERY_THREADS}"], timeout)
    nodes = json.loads(out)["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    heads = {}
    for t in nodes:
        for c in t["comments"]["nodes"][-1:]:
            heads[t["id"]] = (c["id"], bool(c["viewerDidAuthor"]), bool(t["isResolved"]))
    return heads


def _mine(connection):
    """True when the latest entry of a `last: 1` connection is by the viewer."""
    nodes = connection.get("nodes") or []
    return bool(nodes) and bool(nodes[-1].get("viewerDidAuthor"))


def parse(doc):
    """Normalize a GraphQL answer (either query shape) into {number: dict}."""
    if "errors" in doc and not doc.get("data"):
        raise RuntimeError(doc["errors"][0].get("message", "graphql error"))
    data = doc.get("data") or {}
    if "search" in data:
        nodes = data["search"]["nodes"]
        if len(nodes) >= SEARCH_CAP:
            print(f"pr_watch: warning: the search of open PRs hit its cap of {SEARCH_CAP}; "
                  "some PRs are not watched (pass their numbers)", file=sys.stderr)
    else:
        nodes = list((data.get("repository") or {}).values())
    prs = {}
    for n in nodes:
        if not n:
            continue
        commit = (n.get("commits") or {}).get("nodes") or [{}]
        rollup = ((commit[0].get("commit") or {}).get("statusCheckRollup") or {}).get("state") or "NONE"
        prs[n["number"]] = {
            "number": n["number"],
            "title": n.get("title") or "",
            "url": n.get("url") or "",
            "base": n.get("baseRefName") or "",
            "base_sha": n.get("baseRefOid") or "",
            "state": n["state"],
            "draft": bool(n.get("isDraft")),
            "mergeable": n.get("mergeable") or "UNKNOWN",
            "checks": rollup,
            "review": n.get("reviewDecision") or "NONE",
            "threads": sum(1 for t in n["reviewThreads"]["nodes"] if not t["isResolved"]),
            "all_threads": len(n["reviewThreads"]["nodes"]),
            "comments": n["comments"]["totalCount"],
            "reviews": n["reviews"]["totalCount"],
            "comments_mine": _mine(n["comments"]),
            "reviews_mine": _mine(n["reviews"]),
            "labels": sorted(l["name"] for l in n["labels"]["nodes"]),
            "sha": n["headRefOid"],
        }
    return prs


def line(p):
    return (f"#{p['number']} {p['state']}{' draft' if p['draft'] else ''} merge={p['mergeable']} "
            f"checks={p['checks']} review={p['review']} threads={p['threads']} "
            f"comments={p['comments']} reviews={p['reviews']} "
            f"labels={','.join(p['labels']) or '-'} sha={p['sha'][:7]}")


PRIORITY = (13, 14, 12, 10, 11, 15, 16, 17, 18)


def keep_known_mergeable(old, new):
    """UNKNOWN means GitHub has not computed it yet: keep the last known value."""
    for num, b in new.items():
        a = old.get(num)
        if a is not None and b["mergeable"] == "UNKNOWN":
            b["mergeable"] = a["mergeable"]


def diff(old, new):
    """Compare two snapshots. Return every (exit code, reason) found, in priority order;
    an empty list means no change."""
    found = []
    for num, b in new.items():
        a = old.get(num)
        if a is None:
            continue
        if b["state"] == "MERGED" and a["state"] != "MERGED":
            found.append((13, f"#{num} merged"))
        elif b["state"] == "CLOSED" and a["state"] != "CLOSED":
            found.append((14, f"#{num} closed without merging"))
        if b["state"] != "OPEN":
            continue
        if b["mergeable"] == "CONFLICTING" and a["mergeable"] != "CONFLICTING":
            found.append((12, f"#{num} has a merge conflict"))
        if b["checks"] in ("FAILURE", "ERROR") and a["checks"] not in ("FAILURE", "ERROR"):
            found.append((10, f"#{num} check failed"))
        if b["reviews"] > a["reviews"]:
            found.append((11, f"#{num} new review"))
        elif b["comments"] > a["comments"]:
            found.append((11, f"#{num} new comment"))
        elif b["threads"] > a["threads"]:
            found.append((11, f"#{num} new unresolved thread"))
        elif b["review"] != a["review"] and b["review"] in ("CHANGES_REQUESTED", "APPROVED"):
            found.append((11, f"#{num} review decision is now {b['review']}"))
        if b["review"] != a["review"] and b["review"] not in ("CHANGES_REQUESTED", "APPROVED"):
            found.append((15, f"#{num} review decision changed from {a['review']} to {b['review']}"))
        if a["draft"] and not b["draft"]:
            found.append((16, f"#{num} is ready for review"))
        if b["sha"] != a["sha"]:
            found.append((17, f"#{num} has a new head commit {b['sha'][:7]}"))
        if b["checks"] == "SUCCESS" and a["checks"] != "SUCCESS":
            found.append((18, f"#{num} all checks pass"))
    return sorted(found, key=lambda hit: PRIORITY.index(hit[0]))


def main_cli(argv=None, sleep=time.sleep):
    ap = argparse.ArgumentParser(description="Watch pull requests with one GraphQL query.")
    ap.add_argument("numbers", nargs="*", type=int, help="PR numbers (default: open PRs of the current user)")
    ap.add_argument("--snapshot", action="store_true", help="print one line per PR and exit 0")
    ap.add_argument("--interval", type=float, default=60, help="seconds between polls (default 60)")
    ap.add_argument("--timeout", type=float, default=0, help="give up after SECONDS with exit 3 (default: never)")
    ap.add_argument("--repo", help="OWNER/NAME (default: the repo of the current folder)")
    args = ap.parse_args(argv)
    if args.interval <= 0:
        ap.error("--interval must be positive")

    try:
        slug = repo_slug(args.repo)
        base = fetch(slug, args.numbers)
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
        print(f"pr_watch: {e}", file=sys.stderr)
        return 4
    if args.snapshot:
        for num in sorted(base):
            print(line(base[num]))
        if not base:
            print("no pull requests")
        return 0
    if not base:
        print("pr_watch: no pull requests to watch")
        return 0

    open_now = [n for n, p in base.items() if p["state"] == "OPEN"]
    if not open_now:
        merged = sorted(n for n, p in base.items() if p["state"] == "MERGED")
        closed = sorted(n for n, p in base.items() if p["state"] != "MERGED")
        if merged:
            print(f"#{merged[0]} is already merged")
            return 13
        print(f"#{closed[0]} is already closed without merging")
        return 14

    start = time.monotonic()
    failures = 0
    while True:
        left = args.timeout - (time.monotonic() - start) if args.timeout else None
        if left is not None and left <= 0:
            print(f"no change after {int(args.timeout)}s")
            return 3
        sleep(min(args.interval, left) if left is not None else args.interval)
        left = args.timeout - (time.monotonic() - start) if args.timeout else None
        # A slow gh call may not push the run past --timeout by more than a few seconds.
        call_timeout = GH_TIMEOUT if left is None else max(2, min(GH_TIMEOUT, left + 2))
        try:
            cur = fetch(slug, args.numbers, call_timeout)
            gone = sorted(set(base) - set(cur))
            if gone and not args.numbers:
                # A merged or closed PR drops out of the open search; read its state by number.
                cur.update(fetch(slug, gone, call_timeout))
            failures = 0
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
            failures += 1
            print(f"pr_watch: gh failed ({failures} of 3): {e}", file=sys.stderr)
            if failures >= 3:
                print("pr_watch: gh failed 3 times in a row", file=sys.stderr)
                return 4
            continue
        keep_known_mergeable(base, cur)
        hits = diff(base, cur)
        if hits:
            for _, reason in hits:
                print(reason)
            return hits[0][0]
        # Roll the baseline forward: the next poll is compared with this one.
        base.update(cur)


if __name__ == "__main__":
    sys.exit(main_cli())
