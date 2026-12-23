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
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard_lib  # noqa: E402  (also puts scripts/ on sys.path)
from ledger import Ledger  # noqa: E402

LEDGER_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "ledger.py")
REASK_HOURS = 4
GH_TIMEOUT = 5
MAX_PRS = 10  # read at the same time, so they stay inside the hook's time limit
REF = r"(https://github\.com/[\w.-]+/[\w.-]+/pull/\d+|(?:(?:PR|pull request)\s*#?|#)\d+)"
HANDOVERS = [re.compile(p, re.IGNORECASE) for p in (
    r"\b(?:merge|review)\s+[\[*_`]*" + REF,
    REF + r"[\])*_`]*\s+(?:is\s+(?:now\s+)?ready\s+(?:to\s+merge|for\s+review)"
          r"|(?:is\s+)?(?:now\s+)?ready\s+for\s+your\s+review)\b",
    r"\b(?:now\s+)?ready\s+(?:to\s+merge|for\s+(?:your\s+)?review):\s*[\[*_`]*" + REF,
)]
NEGATED = re.compile(r"(?:\bnot|\bnever|n['\u2019]t)(?:\s+yet)?\s+$", re.IGNORECASE)
LEAD = "Ask these again with AskUserQuestion, word for word. The answer is saved for you."
QUESTION = ('Question (Q): offer its own options again plus "Drop it", at most 4 options, with "Drop it" only once. If '
            'it has 4 already, leave "Drop it" out and say before the dialog that the user can type it. If the user '
            'says to work on it or file it instead, settle the question with ledger.py resolve <Q-ID> done '
            '--answer "...", or remove a hold on it with pr_ready.py hold <PR> --after none: a PR that waits for it stays held until then.')
REQUEST = "Request (R): offer work on it, file it, or drop it."
LANDING = ('Close each landing with deploy evidence or "no deploy needed", or leave it open while a step of the '
           'user is left.')


def handovers(reply):
    """The PRs (URL or number) that the reply hands to the user to merge or review."""
    refs = []
    for m in (m for pattern in HANDOVERS for m in pattern.finditer(reply)):
        if not NEGATED.search(reply[:m.start()]):
            ref = m.group(1)
            ref = ref if ref.startswith("https:") else re.search(r"\d+$", ref).group()
            if ref not in refs:
                refs.append(ref)
    return refs


def is_draft(ref, cwd):
    try:
        out = subprocess.run(["gh", "pr", "view", ref, "--json", "isDraft,number"], cwd=cwd,
                             capture_output=True, text=True, timeout=GH_TIMEOUT)
        return out.returncode == 0 and json.loads(out.stdout)["isDraft"] is True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def listed(lead, items):
    """The lead and one line for each item, with the options of a question."""
    lines = [lead]
    for i in items:
        options = " (options: %s)" % "; ".join(i["options"]) if i["kind"] == "question" and i["options"] else ""
        lines.append("  %s: %s%s" % (i["id"], " ".join(i["text"].split()), options))
    return "\n".join(lines)


def main():
    data = guard_lib.gate("due_gate")
    if not data or data.get("agent_id") or data.get("stop_hook_active"):
        return
    cwd = data.get("cwd") or os.getcwd()
    refs = handovers(str(data.get("last_assistant_message") or ""))
    with ThreadPoolExecutor(MAX_PRS) as pool:
        drafts = list(pool.map(lambda ref: is_draft(ref, cwd), refs[:MAX_PRS]))
    notes = ["#%s is a draft. Finish what is left and mark it ready before you ask the user to merge or "
             "review it." % ref.rsplit("/", 1)[-1] for ref, found in zip(refs, drafts) if found]
    if notes and refs[MAX_PRS:]:
        notes.append("Not checked: %s." % ", ".join("#" + ref.rsplit("/", 1)[-1] for ref in refs[MAX_PRS:]))
    hours = guard_lib.load_config().get("reask_hours")
    if not guard_lib.is_number(hours) or not hours > 0:
        hours = REASK_HOURS
    led = Ledger(cwd)
    now = time.time()
    due = led.due(now, hours)
    if due:
        landings = [i for i in due if i["kind"] == "landing"]
        asks = [i for i in due if i["kind"] != "landing"]
        if asks:
            kinds = {i["kind"] for i in asks}
            rules = [rule for kind, rule in (("question", QUESTION), ("request", REQUEST)) if kind in kinds]
            notes.append("\n".join([listed(LEAD, asks)] + rules))
        if landings:
            notes.append(listed(LANDING, landings))
        notes.append('ledger.py: python3 -I "%s" resolve ID STATUS [--answer ANSWER]' % LEDGER_PY)
        led.mark_asked([i["id"] for i in due], now)
    if notes:
        guard_lib.emit({"decision": "block", "reason": "\n\n".join(notes)})


if __name__ == "__main__":
    guard_lib.run_safely(main)
