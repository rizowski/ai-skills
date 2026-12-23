#!/usr/bin/env python3
"""Keep open questions, unfinished requests, decisions and landings per repo, across sessions.

Usage: python3 -I ledger.py add KIND TEXT [--ref REF]
       python3 -I ledger.py resolve ID STATUS [--answer ANSWER] [--ref REF]
       python3 -I ledger.py list [--open] [--json]
       python3 -I ledger.py find WORDS...

KIND is question, request, decision or landing.
STATUS is open, answered, working, filed, dropped or done. An answered question needs --answer.

The repo is the one of the current folder; its worktrees share one file,
ledger/<slug>.json in the state folder (ORCHESTRATOR_STATE_DIR, default
~/.claude/orchestrator-state). The file also holds what is known about each PR.

Exit codes: 0 done, 1 the ledger could not be locked, read or written, 2 bad usage.
"""

import argparse
import contextlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orch_state  # noqa: E402

PREFIXES = {"question": "Q", "request": "R", "decision": "D", "landing": "L"}
STATUSES = ("open", "answered", "working", "filed", "dropped", "done")
ASKABLE = ("question", "request", "landing")
LOCK_TIMEOUT = 5


def _normalized(text):
    return " ".join(text.split()).casefold()


def _number(item):
    return int(item["id"].split("-")[1])


def _new_item(data, kind, text, options, status, answer, ref, now):
    item_id = "%s-%d" % (PREFIXES[kind], data["next"])
    data["next"] += 1
    item = {"id": item_id, "kind": kind, "text": text, "options": list(options), "status": status,
            "answer": answer, "ref": ref, "created": now, "last_asked": now, "asked": 1}
    data["items"][item_id] = item
    return item


def _find_open(data, kind, text):
    """The open item of this kind with this text. A question also matches an open request, because
    a request is asked again as a question."""
    for wanted in (kind, "request") if kind == "question" else (kind,):
        for item in data["items"].values():
            if item["status"] == "open" and item["kind"] == wanted and _normalized(item["text"]) == _normalized(text):
                return item
    return None


class UnknownId(KeyError):
    """No item has this id."""


class Ledger:
    def __init__(self, cwd):
        self.path = os.path.join(orch_state.state_dir(), "ledger", orch_state.project_slug(cwd) + ".json")

    def _read(self, set_aside=False):
        """The file as a dict. set_aside renames a broken file; only a caller holding the lock may."""
        empty = {"next": 1, "items": {}, "prs": {}}
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if not (isinstance(data, dict) and isinstance(data.get("next"), int)
                    and isinstance(data.get("items"), dict) and isinstance(data.get("prs"), dict)):
                raise ValueError("wrong shape")
        except FileNotFoundError:
            return empty
        except ValueError as e:
            print("ledger: %s is unreadable (%s)" % (self.path, type(e).__name__), file=sys.stderr)
            if set_aside:
                os.replace(self.path, "%s.broken-%d" % (self.path, time.time_ns()))
            return empty
        return data

    @contextlib.contextmanager
    def _change(self):
        """The data under the lock; it is written back when the block ends without an error."""
        with orch_state.file_lock(self.path + ".lock", LOCK_TIMEOUT) as locked:
            if not locked:
                raise RuntimeError("could not lock %s" % self.path)
            data = self._read(set_aside=True)
            yield data
            orch_state.write_json_atomic(self.path, data)

    def _items(self):
        return sorted(self._read()["items"].values(), key=_number)

    def add(self, kind, text, options=(), ref=None, now=None):
        """A new open item, or the open item that already has this text (see _find_open).

        That item keeps its kind and takes the new options and ref when they are not empty. The options
        that it had at first stay in `first_options`."""
        if kind not in PREFIXES:
            raise ValueError("unknown kind %r" % kind)
        now = time.time() if now is None else now
        with self._change() as data:
            item = _find_open(data, kind, text)
            if item is None:
                return _new_item(data, kind, text, options, "open", None, ref, now)
            item["asked"] += 1
            item["last_asked"] = now
            item.setdefault("first_options", item["options"])
            item["options"] = list(options) or item["options"]
            item["ref"] = ref or item["ref"]
            return item

    def resolve(self, item_id, status, answer=None, ref=None):
        """Set the status. An answered question is also kept as a decision."""
        if status not in STATUSES:
            raise ValueError("unknown status %r" % status)
        with self._change() as data:
            if item_id not in data["items"]:
                raise UnknownId(item_id)
            item = data["items"][item_id]
            repeated = item["status"] == "answered" and answer in (None, item["answer"])
            if status == "answered" and item["kind"] == "question" and not repeated and not answer:
                raise ValueError("an answered question needs an answer")
            item["status"] = status
            if answer is not None:
                item["answer"] = answer
            if ref is not None:
                item["ref"] = ref
            if status == "answered" and item["kind"] == "question" and not repeated:
                _new_item(data, "decision", item["text"], (), "done", item["answer"], item["ref"], time.time())
            return item

    def open_item(self, kind, text):
        """The open item that `add` would update, or None."""
        return _find_open(self._read(), kind, text)

    def open_items(self):
        return [i for i in self._items() if i["status"] == "open"]

    def due(self, now, hours=4):
        """Open items that wait for the user and were last asked at least `hours` ago."""
        return [i for i in self.open_items() if i["kind"] in ASKABLE and now - i["last_asked"] >= hours * 3600]

    def mark_asked(self, ids, now):
        with self._change() as data:
            for item_id in ids:
                if item_id in data["items"]:
                    data["items"][item_id]["last_asked"] = now

    def find(self, words):
        """Items with every word in their text or answer, newest first."""
        words = [w.casefold() for w in words]
        found = []
        for item in self._items():
            haystack = ("%s\n%s" % (item["text"], item["answer"] or "")).casefold()
            if all(w in haystack for w in words):
                found.append(item)
        return sorted(found, key=lambda i: (i["created"], _number(i)), reverse=True)

    def pr(self, number):
        return self._read()["prs"].get(str(number), {})

    def prs(self):
        """What is known about every PR, keyed by number."""
        return {int(n): rec for n, rec in self._read()["prs"].items()}

    def set_pr(self, number, **fields):
        """Merge fields into what is known about a PR. A field set to None is removed."""
        with self._change() as data:
            pr = data["prs"].setdefault(str(number), {})
            for name, value in fields.items():
                if value is None:
                    pr.pop(name, None)
                else:
                    pr[name] = value
            return pr

    def clear_pr(self, number, name, value):
        """Remove a PR's field only when it still holds `value`, in one locked step."""
        with self._change() as data:
            pr = data["prs"].get(str(number), {})
            if pr.get(name) == value:
                pr.pop(name, None)


def line(item):
    answer = " -> %s" % item["answer"] if item["answer"] is not None else ""
    return "%s %s: %s%s" % (item["id"], item["status"], " ".join(item["text"].split()), answer)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add")
    add.add_argument("kind")
    add.add_argument("text")
    add.add_argument("--ref")
    res = sub.add_parser("resolve")
    res.add_argument("id")
    res.add_argument("status")
    res.add_argument("--answer")
    res.add_argument("--ref")
    lst = sub.add_parser("list")
    lst.add_argument("--open", action="store_true")
    lst.add_argument("--json", action="store_true")
    sub.add_parser("find").add_argument("words", nargs="+")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    try:
        led = Ledger(os.getcwd())
        if args.cmd == "add":
            items = [led.add(args.kind, args.text, ref=args.ref)]
        elif args.cmd == "resolve":
            items = [led.resolve(args.id, args.status, args.answer, args.ref)]
        elif args.cmd == "find":
            items = led.find(args.words)
        else:
            items = led.open_items() if args.open else led.find([])[::-1]
        text = json.dumps(items) if args.cmd == "list" and args.json else "\n".join(map(line, items))
    except ValueError as e:
        print("ledger: %s" % e, file=sys.stderr)
        return 2
    except UnknownId:
        print("ledger: unknown id %s" % args.id, file=sys.stderr)
        return 2
    except KeyError as e:
        print("ledger: an item in %s has no %s" % (led.path, e), file=sys.stderr)
        return 1
    except (RuntimeError, OSError) as e:
        print("ledger: %s" % e, file=sys.stderr)
        return 1
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
