#!/usr/bin/env python3
"""List the user's open issues and PRs that wait with no activity, one line each.

Usage: python3 -I followups.py [--days N] [--repo OWNER/NAME] [--label NAME ...]
                               [--count] [--snooze NUMBER DAYS]

Waiting means:
  - a PR of the user (author:@me) that has a waiting label (default "ready for
    review", repeat --label to change the list)
  - an issue assigned to the user that has an open linked PR (a PR in the
    issue's cross references that is open and closes or mentions the issue)
It is listed when the item had no update for --days days (default 3).

--count prints only the number of items (used by sweep.sh).
--snooze NUMBER DAYS hides that number until DAYS days from now. Snoozes live in
followups.json in the state folder (ORCHESTRATOR_STATE_DIR, default
~/.claude/orchestrator-state), keyed by repo.

Exit codes: 0 done, 2 bad usage, 4 gh failed.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

DEFAULT_LABELS = ["ready for review"]

QUERY = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 50) {
    nodes {
      __typename
      ... on PullRequest { number title updatedAt labels(first: 20) { nodes { name } } }
      ... on Issue { number title updatedAt
        timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], first: 50) {
          nodes { ... on CrossReferencedEvent { source { __typename ... on PullRequest { number state } } } } } }
    }
  }
}
"""


def state_dir():
    return os.environ.get("ORCHESTRATOR_STATE_DIR") or os.path.expanduser("~/.claude/orchestrator-state")


def snooze_path():
    return os.path.join(state_dir(), "followups.json")


def load_snoozes():
    try:
        with open(snooze_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_snooze(slug, number, days, now):
    data = load_snoozes()
    repo = data.setdefault(slug, {})
    repo[str(number)] = now + days * 86400
    os.makedirs(state_dir(), exist_ok=True)
    with open(snooze_path(), "w", encoding="utf-8") as f:
        json.dump(data, f)


def gh(args):
    p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip().splitlines()[0] if p.stderr.strip() else "gh failed")
    return p.stdout


def repo_slug(explicit):
    if explicit:
        return explicit
    return gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]).strip()


def fetch(slug):
    """Open PRs of the user, and open issues assigned to the user."""
    out = []
    for q in (f"repo:{slug} is:pr is:open author:@me", f"repo:{slug} is:issue is:open assignee:@me"):
        doc = json.loads(gh(["api", "graphql", "-f", f"query={QUERY}", "-f", f"q={q}"]))
        if "errors" in doc and not doc.get("data"):
            raise RuntimeError(doc["errors"][0].get("message", "graphql error"))
        out.extend(n for n in doc["data"]["search"]["nodes"] if n)
    return out


def age_days(updated_at, now):
    t = datetime.fromisoformat(updated_at.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    return max(0, int((now - t) // 86400))


def linked_open_pr(node):
    events = (node.get("timelineItems") or {}).get("nodes") or []
    for e in events:
        src = (e or {}).get("source") or {}
        if src.get("__typename") == "PullRequest" and src.get("state") == "OPEN":
            return src["number"]
    return None


def select(nodes, days, labels, snoozes, now):
    """Return [(number, kind, age, next_step, title)] sorted by age, oldest first."""
    want = {l.lower() for l in labels}
    rows = []
    for n in nodes:
        number = n["number"]
        if snoozes.get(str(number), 0) > now:
            continue
        age = age_days(n["updatedAt"], now)
        if age < days:
            continue
        if n["__typename"] == "PullRequest":
            names = {l["name"].lower() for l in n["labels"]["nodes"]}
            if not names & want:
                continue
            rows.append((number, "PR", age, "check the review and CI, then ask the user to merge or ping the reviewer", n["title"]))
        else:
            pr = linked_open_pr(n)
            if pr is None:
                continue
            rows.append((number, "issue", age, f"open PR #{pr} is waiting; follow it up before the issue", n["title"]))
    rows.sort(key=lambda r: -r[2])
    return rows


def line(row):
    number, kind, age, step, title = row
    return f"#{number} {kind} idle {age}d: {step}  ({title[:50]})"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--repo")
    ap.add_argument("--label", action="append", dest="labels")
    ap.add_argument("--count", action="store_true")
    ap.add_argument("--snooze", nargs=2, metavar=("NUMBER", "DAYS"))
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    now = time.time()
    try:
        slug = repo_slug(args.repo)
        if args.snooze:
            number, days = int(args.snooze[0]), int(args.snooze[1])
            if days < 1:
                raise ValueError
            save_snooze(slug, number, days, now)
            print(f"#{number} snoozed for {days} day(s) in {slug}")
            return 0
        rows = select(fetch(slug), args.days, args.labels or DEFAULT_LABELS, load_snoozes().get(slug, {}), now)
    except ValueError:
        print("followups: NUMBER and DAYS must be whole numbers, DAYS at least 1", file=sys.stderr)
        return 2
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        print(f"followups: {e}", file=sys.stderr)
        return 4
    if args.count:
        print(len(rows))
    elif rows:
        print("\n".join(line(r) for r in rows))
    else:
        print(f"no follow-ups (nothing idle {args.days}+ days)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
