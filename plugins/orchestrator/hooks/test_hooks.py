"""Tests for the orchestrator command hooks. Run: cd plugins/orchestrator/hooks && python3 -m unittest"""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import agent_guard  # noqa: E402
import guard_lib  # noqa: E402
import report_check  # noqa: E402
import stop_watch  # noqa: E402

SWEEP_SH = os.path.join(os.path.dirname(HERE), "scripts", "sweep.sh")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = self.tmp.name
        self.env = dict(os.environ, ORCHESTRATOR_STATE_DIR=self.state)
        os.environ["ORCHESTRATOR_STATE_DIR"] = self.state

    def tearDown(self):
        os.environ.pop("ORCHESTRATOR_STATE_DIR", None)
        self.tmp.cleanup()

    def mark(self, sid="s1", age=0):
        os.makedirs(os.path.join(self.state, "sessions"), exist_ok=True)
        path = os.path.join(self.state, "sessions", sid)
        open(path, "w").close()
        if age:
            t = time.time() - age
            os.utime(path, (t, t))

    def config(self, **kw):
        with open(os.path.join(self.state, "config.json"), "w") as f:
            json.dump(kw, f)

    def run_hook(self, script, payload):
        out = subprocess.run([sys.executable, os.path.join(HERE, script)], input=json.dumps(payload),
                             capture_output=True, text=True, env=self.env, timeout=30)
        return out.returncode, out.stdout


def agent_payload(sid="s1", **ti):
    return {"session_id": sid, "tool_name": "Agent", "tool_input": ti}


class Marker(Base):
    def test_no_marker_is_silent(self):
        rc, out = self.run_hook("agent_guard.py", agent_payload(subagent_type="fork"))
        self.assertEqual((rc, out), (0, ""))

    def test_old_marker_ignored_and_pruned(self):
        self.mark(age=8 * 86400)
        self.assertFalse(guard_lib.has_marker("s1"))
        guard_lib.prune_markers()
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions", "s1")))

    def test_bad_stdin_exits_zero(self):
        out = subprocess.run([sys.executable, os.path.join(HERE, "agent_guard.py")], input="not json",
                             capture_output=True, text=True, env=self.env)
        self.assertEqual((out.returncode, out.stdout), (0, ""))

    def test_sweep_sh_writes_marker(self):
        repo = os.path.join(self.state, "repo")
        subprocess.run(["git", "init", "-q", repo], check=True)
        env = dict(self.env, CLAUDE_CODE_SESSION_ID="abc-123")
        old = os.path.join(self.state, "sessions", "old")
        os.makedirs(os.path.dirname(old))
        open(old, "w").close()
        t = time.time() - 9 * 86400
        os.utime(old, (t, t))
        out = subprocess.run(["bash", SWEEP_SH, "--no-fetch", "--no-projects"], cwd=repo, env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertIn("hooks: on for session abc-123", out.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.state, "sessions", "abc-123")))
        self.assertFalse(os.path.exists(old))


class AgentGuard(Base):
    def go(self, **ti):
        self.mark()
        rc, out = self.run_hook("agent_guard.py", agent_payload(**ti))
        self.assertEqual(rc, 0)
        return json.loads(out)["hookSpecificOutput"] if out else None

    def test_fork_denied(self):
        r = self.go(subagent_type="fork", model="sonnet")
        self.assertEqual(r["permissionDecision"], "deny")
        self.assertIn("fork", r["permissionDecisionReason"])

    def test_missing_model_denied_for_unpinned_type(self):
        r = self.go(subagent_type="Explore", prompt="x")
        self.assertIn("model", r["permissionDecisionReason"])

    def test_pinned_plugin_agents_need_no_model(self):
        self.assertIsNone(self.go(subagent_type="orchestrator:scout", prompt="x"))
        self.assertIsNone(self.go(subagent_type="orchestrator:worker", isolation="worktree"))

    def test_writing_type_needs_worktree(self):
        r = self.go(subagent_type="general-purpose", model="sonnet", prompt="build it")
        self.assertIn("worktree", r["permissionDecisionReason"])
        self.assertIsNone(self.go(subagent_type="general-purpose", model="sonnet", isolation="worktree"))

    def test_read_only_background_exempt(self):
        ok = self.go(subagent_type="general-purpose", model="sonnet", run_in_background=True, prompt="Read-only. List files.")
        self.assertIsNone(ok)
        fg = self.go(subagent_type="general-purpose", model="sonnet", prompt="Read-only. List files.")
        self.assertIsNotNone(fg)  # not in the background: no exemption

    def test_config_writing_agents_and_switch(self):
        self.config(writing_agents=["custom"])
        self.assertIsNone(self.go(subagent_type="general-purpose", model="sonnet"))
        self.assertIsNotNone(self.go(subagent_type="custom", model="sonnet"))
        self.config(agent_guard=False)
        self.assertIsNone(self.go(subagent_type="fork"))

    def test_other_tools_never_blocked(self):
        self.mark()
        rc, out = self.run_hook("agent_guard.py", {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "ls"}})
        self.assertEqual((rc, out), (0, ""))


class StopWatch(Base):
    def test_problems_parse(self):
        pr = ("#1 OPEN merge=MERGEABLE checks=SUCCESS review=NONE\n"
              "#2 OPEN draft merge=CONFLICTING checks=FAILURE review=NONE\n"
              "#3 MERGED merge=UNKNOWN checks=FAILURE review=NONE\n")
        lines = stop_watch.problems(pr, "worktree sweep (dry run): 2 removable, 1 kept")
        self.assertEqual(lines, ["PR #2: failed check, conflict", "2 removable worktree(s): run worktree_sweep.py --apply"])
        self.assertEqual(stop_watch.problems("#1 OPEN merge=MERGEABLE checks=PENDING\n", "0 removable"), [])

    def run_main(self, payload, lines):
        old_gate_in, old_problems, old_run = sys.stdin, stop_watch.problems, stop_watch.run_script
        stop_watch.problems = lambda a, b: lines
        stop_watch.run_script = lambda n, a: ""
        sys.stdin = io.StringIO(json.dumps(payload))
        buf, old_out = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            stop_watch.main()
        finally:
            sys.stdout, sys.stdin = old_out, old_gate_in
            stop_watch.problems, stop_watch.run_script = old_problems, old_run
        return buf.getvalue()

    def test_blocks_once_then_rate_limited_and_deduped(self):
        self.mark()
        p = {"session_id": "s1"}
        first = json.loads(self.run_main(p, ["PR #2: conflict"]))
        self.assertEqual(first["decision"], "block")
        self.assertIn("PR #2", first["reason"])
        self.assertEqual(self.run_main(p, ["PR #2: conflict"]), "")  # within 10 minutes
        path = os.path.join(self.state, "stop_watch.json")
        st = json.load(open(path))
        st["s1"]["ts"] -= 700
        json.dump(st, open(path, "w"))
        self.assertEqual(self.run_main(p, ["PR #2: conflict"]), "")  # same content
        st = json.load(open(path))
        st["s1"]["ts"] -= 700
        json.dump(st, open(path, "w"))
        self.assertIn("PR #5", self.run_main(p, ["PR #5: failed check"]))  # new content

    def test_quiet_stop_hook_active_no_marker_and_switch(self):
        self.assertEqual(self.run_main({"session_id": "s1"}, ["x"]), "")  # no marker
        self.mark()
        self.assertEqual(self.run_main({"session_id": "s1", "stop_hook_active": True}, ["x"]), "")
        self.assertEqual(self.run_main({"session_id": "s1"}, []), "")
        self.config(stop_watch=False)
        self.assertEqual(self.run_main({"session_id": "s1"}, ["x"]), "")

    def test_script_exit_zero_on_real_run(self):
        self.mark()
        rc, _ = self.run_hook("stop_watch.py", {"session_id": "s1"})
        self.assertEqual(rc, 0)


class ReportCheck(Base):
    def go(self, text, sid="s1", **extra):
        self.mark()
        payload = {"session_id": sid, "hook_event_name": "SubagentStop", "last_assistant_message": text}
        payload.update(extra)
        rc, out = self.run_hook("report_check.py", payload)
        self.assertEqual(rc, 0)
        return json.loads(out) if out else None

    GOOD = "Done. Committed 1a2b3c4 on the branch.\nunit tests: exit 0\nlint: exit code 0\n" + "x" * 20

    def test_ok_report_is_silent(self):
        self.assertIsNone(self.go(self.GOOD))

    def test_missing_checks_blocks(self):
        r = self.go("Changed the parser and committed 1a2b3c4 to the branch. All good, ready for review.")
        self.assertEqual(r["decision"], "block")
        self.assertIn("exit code", r["reason"])

    def test_code_review_claim_blocks(self):
        r = self.go(self.GOOD + "\nI ran /code-review and it came back clean.")
        self.assertEqual(r["decision"], "block")
        self.assertIn("/code-review", r["reason"])

    def test_negated_review_claim_ignored(self):
        self.assertIsNone(self.go(self.GOOD + "\nI did not run /code-review; the orchestrator does."))

    def test_read_only_report_silent(self):
        self.assertIsNone(self.go("The function lives in src/a.py near line 40; nothing else uses it anywhere."))

    def test_stop_hook_active_never_blocks(self):
        self.assertIsNone(self.go("committed 1a2b3c4 with no checks named in this long report text", stop_hook_active=True))

    def test_switch_off(self):
        self.config(report_check=False)
        self.assertIsNone(self.go("committed 1a2b3c4 with no checks named in this long report text here"))

    def test_no_marker_is_silent(self):
        rc, out = self.run_hook("report_check.py", {"session_id": "zz", "last_assistant_message":
                                                    "committed 1a2b3c4 with no checks named in this long report"})
        self.assertEqual((rc, out), (0, ""))

    def test_marker_matched_by_parent_transcript_name(self):
        self.mark("parent1")
        payload = {"session_id": "other", "transcript_path": "/x/parent1.jsonl",
                   "last_assistant_message": "committed 1a2b3c4 with no checks named in this long report"}
        rc, out = self.run_hook("report_check.py", payload)
        self.assertEqual(json.loads(out)["decision"], "block")

    def test_reads_agent_transcript_and_handback_message(self):
        path = os.path.join(self.state, "agent.jsonl")
        rec = {"message": {"role": "assistant", "content": [
            {"type": "text", "text": "Finished."},
            {"type": "tool_use", "name": "SubagentHandback",
             "input": {"message": "Committed 1a2b3c4 on the branch, all done and pushed upstream."}}]}}
        with open(path, "w") as f:
            f.write(json.dumps(rec) + "\n")
        r = self.go("", agent_transcript_path=path)
        self.assertEqual(r["decision"], "block")

    def test_worktree_with_commits_counts_as_changed(self):
        repo = os.path.join(self.state, "r", ".claude", "worktrees", "w")
        os.makedirs(repo)
        git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
        r = self.go("Updated the parser as asked, everything is in place and ready now.", cwd=repo)
        self.assertEqual(r["decision"], "block")
        self.assertIsNone(self.go("Updated the parser as asked, everything is in place and ready now.", cwd=self.state))


if __name__ == "__main__":
    unittest.main()
