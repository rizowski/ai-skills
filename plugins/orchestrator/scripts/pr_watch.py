#!/usr/bin/env python3
"""Watch pull requests with one GraphQL query, and wake only on a change.

Usage: python3 -I pr_watch.py [--snapshot] [--interval SECONDS] [--timeout SECONDS]
                              [--repo OWNER/NAME] [NUMBER ...]

With no numbers it watches every open PR of the current user (author:@me) in
the repo of the current folder. One `gh api graphql` call reads them all.

--snapshot prints one compact line per PR and exits 0.

Watch mode takes a first snapshot as the baseline, then polls every
--interval seconds (default 60). It prints a one-line reason and exits when a
PR changes against the baseline. Start it with run_in_background so the
session wakes only on a change.

Exit codes:
  0   snapshot printed (also: no PRs to watch)
  2   bad usage
  3   --timeout passed with no change
  4   gh failed 3 times in a row
  10  a check failed (rollup became FAILURE or ERROR)
  11  a review, a comment or a new unresolved thread arrived, or the review
      decision changed
  12  a merge conflict appeared
  13  a PR merged
  14  a PR closed without merging
When several things change at once, the first code of this list wins:
13, 14, 12, 10, 11.
"""

import argparse
import json
import subprocess
import sys
import time

FIELDS = """
number state isDraft mergeable reviewDecision headRefOid
labels(first: 20) { nodes { name } }
comments { totalCount }
reviews { totalCount }
reviewThreads(first: 100) { nodes { isResolved } }
commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
"""

QUERY_OPEN = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 50) { nodes { ... on PullRequest { %s } } }
}
""" % FIELDS


def query_numbers(numbers):
    parts = [f"p{n}: pullRequest(number: {int(n)}) {{ {FIELDS} }}" for n in numbers]
    return "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { %s } }" % " ".join(parts)


def gh(args):
    p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip().splitlines()[0] if p.stderr.strip() else "gh failed")
    return p.stdout


def repo_slug(explicit):
    if explicit:
        return explicit
    return gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]).strip()


def fetch(slug, numbers):
    """Run the query and return normalized PRs keyed by number."""
    owner, name = slug.split("/", 1)
    if numbers:
        out = gh(["api", "graphql", "-F", f"owner={owner}", "-F", f"name={name}", "-f", f"query={query_numbers(numbers)}"])
    else:
        out = gh(["api", "graphql", "-f", f"query={QUERY_OPEN}", "-f", f"q=repo:{slug} is:pr is:open author:@me"])
    return parse(json.loads(out))


def parse(doc):
    """Normalize a GraphQL answer (either query shape) into {number: dict}."""
    if "errors" in doc and not doc.get("data"):
        raise RuntimeError(doc["errors"][0].get("message", "graphql error"))
    data = doc.get("data") or {}
    if "search" in data:
        nodes = data["search"]["nodes"]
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
            "state": n["state"],
            "draft": bool(n.get("isDraft")),
            "mergeable": n.get("mergeable") or "UNKNOWN",
            "checks": rollup,
            "review": n.get("reviewDecision") or "NONE",
            "threads": sum(1 for t in n["reviewThreads"]["nodes"] if not t["isResolved"]),
            "comments": n["comments"]["totalCount"],
            "reviews": n["reviews"]["totalCount"],
            "labels": sorted(l["name"] for l in n["labels"]["nodes"]),
            "sha": n["headRefOid"],
        }
    return prs


def line(p):
    return (f"#{p['number']} {p['state']}{' draft' if p['draft'] else ''} merge={p['mergeable']} "
            f"checks={p['checks']} review={p['review']} threads={p['threads']} "
            f"comments={p['comments']} reviews={p['reviews']} "
            f"labels={','.join(p['labels']) or '-'} sha={p['sha'][:7]}")


# (exit code, check) in priority order.
def diff(old, new):
    """Compare two snapshots. Return (exit code, reason) or None for no change."""
    found = {}
    for num, b in new.items():
        a = old.get(num)
        if a is None:
            continue
        if b["state"] == "MERGED" and a["state"] != "MERGED":
            found.setdefault(13, f"#{num} merged")
        elif b["state"] == "CLOSED" and a["state"] != "CLOSED":
            found.setdefault(14, f"#{num} closed without merging")
        if b["state"] != "OPEN":
            continue
        if b["mergeable"] == "CONFLICTING" and a["mergeable"] != "CONFLICTING":
            found.setdefault(12, f"#{num} has a merge conflict")
        if b["checks"] in ("FAILURE", "ERROR") and a["checks"] not in ("FAILURE", "ERROR"):
            found.setdefault(10, f"#{num} check failed")
        if b["reviews"] > a["reviews"]:
            found.setdefault(11, f"#{num} new review")
        elif b["comments"] > a["comments"]:
            found.setdefault(11, f"#{num} new comment")
        elif b["threads"] > a["threads"]:
            found.setdefault(11, f"#{num} new unresolved thread")
        elif b["review"] != a["review"] and b["review"] in ("CHANGES_REQUESTED", "APPROVED"):
            found.setdefault(11, f"#{num} review decision is now {b['review']}")
    for code in (13, 14, 12, 10, 11):
        if code in found:
            return code, found[code]
    return None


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

    start = time.monotonic()
    failures = 0
    while True:
        if args.timeout and time.monotonic() - start >= args.timeout:
            print(f"no change after {int(args.timeout)}s")
            return 3
        sleep(args.interval)
        try:
            cur = fetch(slug, args.numbers)
            gone = sorted(set(base) - set(cur))
            if gone and not args.numbers:
                # A merged or closed PR drops out of the open search; read its state by number.
                cur.update(fetch(slug, gone))
            failures = 0
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
            failures += 1
            if failures >= 3:
                print(f"pr_watch: gh failed 3 times in a row: {e}")
                return 4
            continue
        hit = diff(base, cur)
        if hit:
            print(hit[1])
            return hit[0]
        base.update({n: p for n, p in cur.items() if n not in base})


if __name__ == "__main__":
    sys.exit(main_cli())
