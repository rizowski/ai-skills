#!/usr/bin/env python3
"""Stop hook: do not let the session end a turn with a forgotten item or a draft handed over.

It blocks when
  - open questions, requests or landings of the ledger were last asked `reask_hours` ago or
    more (config, a positive number, default 4). A block marks them asked.
  - the reply asks the user to merge or review a PR that is still a draft, or calls it ready
    for that (one `gh pr view` per PR; a `gh` failure never blocks).
Never when stop_hook_active is true. Config key to switch it off: "due_gate": false.
"""

import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402  (also puts scripts/ on sys.path)
from ledger import Ledger  # noqa: E402

LEDGER_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "ledger.py")
REASK_HOURS = 4
GH_TIMEOUT = 5
MAX_PRS = 3  # keeps the gh calls inside the hook's time limit
REF = r"(https://github\.com/[\w.-]+/[\w.-]+/pull/\d+|(?:(?:PR|pull request)\s*#?|#)\d+)"
HANDOVERS = [re.compile(p, re.IGNORECASE) for p in (
    r"\b(?:merge|review)\s+[\[*_`]*" + REF,
    REF + r"[\])*_`]*\s+(?:is\s+(?:now\s+)?ready\s+(?:to\s+merge|for\s+review)"
          r"|(?:is\s+)?(?:now\s+)?ready\s+for\s+your\s+review)\b",
    r"\b(?:now\s+)?ready\s+(?:to\s+merge|for\s+(?:your\s+)?review):\s*[\[*_`]*" + REF,
)]
NEGATED = re.compile(r"(?:\bnot|\bnever|n['\u2019]t)\s+$", re.IGNORECASE)
LEAD = ("Ask these again with AskUserQuestion. For each, offer: work on it, file it, or drop it. "
        "Record the choice with ledger.py resolve.")
LANDING = 'Close each landing with deploy evidence or "no deploy needed".'


def handovers(reply):
    """The PRs (URL or number) that the reply hands to the user to merge or review."""
    refs = []
    for m in (m for pattern in HANDOVERS for m in pattern.finditer(reply)):
        if not NEGATED.search(reply[:m.start()]):
            ref = m.group(1)
            ref = ref if ref.startswith("https:") else re.search(r"\d+$", ref).group()
            if ref not in refs:
                refs.append(ref)
    return refs[:MAX_PRS]


def is_draft(ref, cwd):
    try:
        out = subprocess.run(["gh", "pr", "view", ref, "--json", "isDraft,number"], cwd=cwd,
                             capture_output=True, text=True, timeout=GH_TIMEOUT)
        return out.returncode == 0 and json.loads(out.stdout)["isDraft"] is True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def listed(lead, items):
    return "\n".join([lead] + ["  %s: %s" % (i["id"], " ".join(i["text"].split())) for i in items])


def main():
    data = guard_lib.gate("due_gate")
    if not data or data.get("agent_id") or data.get("stop_hook_active"):
        return
    cwd = data.get("cwd") or os.getcwd()
    notes = ["#%s is a draft. Finish what is left and mark it ready before you ask the user to merge or "
             "review it." % ref.rsplit("/", 1)[-1]
             for ref in handovers(str(data.get("last_assistant_message") or "")) if is_draft(ref, cwd)]
    hours = guard_lib.load_config().get("reask_hours")
    if not guard_lib.is_number(hours) or not hours > 0:
        hours = REASK_HOURS
    led = Ledger(cwd)
    now = time.time()
    due = led.due(now, hours)
    if due:
        landings = [i for i in due if i["kind"] == "landing"]
        asks = [i for i in due if i["kind"] != "landing"]
        notes += [listed(lead, items) for lead, items in ((LEAD, asks), (LANDING, landings)) if items]
        notes.append('ledger.py: python3 -I "%s" resolve ID STATUS [--answer ANSWER]' % LEDGER_PY)
        led.mark_asked([i["id"] for i in due], now)
    if notes:
        guard_lib.emit({"decision": "block", "reason": "\n\n".join(notes)})


if __name__ == "__main__":
    guard_lib.run_safely(main)
