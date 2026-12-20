"""Tests for the orchestrator command hooks. Run: cd plugins/orchestrator/hooks && python3 -m unittest"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import agent_guard  # noqa: E402
import guard_lib  # noqa: E402
import report_check  # noqa: E402
import stop_watch  # noqa: E402
import worker_limits  # noqa: E402

SWEEP_SH = os.path.join(os.path.dirname(HERE), "scripts", "sweep.sh")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = self.tmp.name
        self.nohome = os.path.join(self.state, "nohome")
        self.env = dict(os.environ, ORCHESTRATOR_STATE_DIR=self.state, HOME=self.nohome)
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

    def test_old_marker_ignored(self):
        self.mark(age=8 * 86400)
        self.assertFalse(guard_lib.has_marker("s1"))  # sweep.sh deletes it at the next launch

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
        out = subprocess.run(["bash", SWEEP_SH, "--no-fetch", "--no-projects", "--orchestrator"], cwd=repo, env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertIn("hooks: on for session abc-123", out.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.state, "sessions", "abc-123")))
        self.assertFalse(os.path.exists(old))


    def test_hook_run_refreshes_marker_mtime(self):
        self.mark(age=6 * 86400)
        path = os.path.join(self.state, "sessions", "s1")
        before = os.path.getmtime(path)
        self.assertTrue(guard_lib.has_marker("s1"))
        self.assertGreater(os.path.getmtime(path), before + 86400)

    def sweep_sh(self, extra_env, path=None, *flags, script=None):
        repo = os.path.join(self.state, "repo")
        if not os.path.isdir(repo):
            subprocess.run(["git", "init", "-q", repo], check=True)
        env = {k: v for k, v in dict(self.env, **extra_env).items() if k != "CLAUDE_CODE_SESSION_ID" or v}
        if "CLAUDE_CODE_SESSION_ID" not in extra_env:
            env.pop("CLAUDE_CODE_SESSION_ID", None)
        if path:
            env["PATH"] = path + os.pathsep + env["PATH"]
        return repo, subprocess.run(["bash", script or SWEEP_SH, "--no-fetch", "--no-projects", *flags], cwd=repo, env=env,
                                    capture_output=True, text=True, timeout=60)

    def test_sweep_sh_without_session_id_writes_no_marker(self):
        # a transcript of this project exists, but the newest one is never guessed
        proj = os.path.join(self.state, "home", ".claude", "projects")
        os.makedirs(proj)
        open(os.path.join(proj, "newest.jsonl"), "w").close()
        _, out = self.sweep_sh({"HOME": os.path.join(self.state, "home")}, None, "--orchestrator")
        self.assertIn("hooks: off (no session id)", out.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions")))

    def test_sweep_sh_without_the_flag_never_marks(self):
        _, out = self.sweep_sh({"CLAUDE_CODE_SESSION_ID": "abc-123"})
        self.assertIn("hooks: not marked", out.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions", "abc-123")))

    def test_sweep_sh_hooks_off_removes_the_marker(self):
        self.mark("abc-123")
        _, out = self.sweep_sh({"CLAUDE_CODE_SESSION_ID": "abc-123"}, None, "--hooks-off")
        self.assertIn("hooks: off for session abc-123", out.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions", "abc-123")))

    def test_sweep_sh_help_prints_the_whole_header(self):
        out = subprocess.run(["bash", SWEEP_SH, "--help"], capture_output=True, text=True, timeout=30).stdout
        for text in ("Usage:", "--orchestrator", "--hooks-off", "Works on macOS bash 3.2"):
            self.assertIn(text, out)
        self.assertNotIn("set -o", out)

    def test_sweep_sh_reports_timeout(self):
        # A slow fake sweep and a short limit: the real time limit (timeout, gtimeout or the
        # python fallback) must stop it. The folder holds a copy of sweep.sh and fake scripts.
        scripts = os.path.join(self.state, "scripts")
        os.makedirs(scripts)
        shutil.copy(SWEEP_SH, scripts)
        shutil.copy(os.path.join(os.path.dirname(SWEEP_SH), "orch_state.py"), scripts)
        for name in ("worktree_sweep.py", "followups.py"):
            with open(os.path.join(scripts, name), "w") as f:
                f.write("import time\ntime.sleep(30)\n")
        bindir = os.path.join(self.state, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "gh"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        repo = os.path.join(self.state, "repo")
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(["git", "-C", repo, "remote", "add", "origin", "https://github.com/acme/w.git"], check=True)
        started = time.time()
        _, out = self.sweep_sh({"SWEEP_TIME_LIMIT": "1"}, bindir, script=os.path.join(scripts, "sweep.sh"))
        self.assertIn("sweep: skipped (timeout)", out.stdout)
        self.assertLess(time.time() - started, 25)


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

    def make_plugin(self, folder, agents):
        root = os.path.join(self.state, "orchestrator", folder)
        os.makedirs(os.path.join(root, ".claude-plugin"))
        os.makedirs(os.path.join(root, "agents"))
        with open(os.path.join(root, ".claude-plugin", "plugin.json"), "w") as f:
            json.dump({"name": "orchestrator"}, f)
        for name, model in agents.items():
            with open(os.path.join(root, "agents", name + ".md"), "w") as f:
                f.write(f"---\nname: {name}\ndescription: x\nmodel: {model}\n---\nbody\n")
        return root

    def test_plugin_name_comes_from_plugin_json_not_folder(self):
        root = self.make_plugin("3.9.0", {"scout": "haiku", "worker": "inherit"})
        pinned = agent_guard.pinned_agents(root, home=self.nohome)
        self.assertIn("orchestrator:scout", pinned)
        self.assertNotIn("3.9.0:scout", pinned)

    def test_model_inherit_is_not_pinned(self):
        pinned = agent_guard.pinned_agents(self.make_plugin("3.9.0", {"scout": "haiku", "worker": "inherit"}), home=self.nohome)
        self.assertNotIn("orchestrator:worker", pinned)
        self.assertNotIn("worker", pinned)

    def test_writing_type_needs_worktree(self):
        r = self.go(subagent_type="general-purpose", model="sonnet", prompt="build it")
        self.assertIn("worktree", r["permissionDecisionReason"])
        self.assertIsNone(self.go(subagent_type="general-purpose", model="sonnet", isolation="worktree"))

    def test_read_only_brief_exempts_without_background(self):
        for extra in ({}, {"run_in_background": True}):
            self.assertIsNone(self.go(subagent_type="general-purpose", model="sonnet",
                                      prompt="Read-only. List files.", **extra))
        self.assertIsNotNone(self.go(subagent_type="general-purpose", model="sonnet", prompt="Fix it."))

    def test_read_only_exemption_only_at_the_start(self):
        for prompt in ("Fix the bug. Do not touch the read-only config.", "Fix it, then change nothing else."):
            self.assertIsNotNone(self.go(subagent_type="general-purpose", model="sonnet", prompt=prompt), prompt)
        for prompt in ("Change nothing. Report the callers.", "  **Read-only**: list files."):
            self.assertIsNone(self.go(subagent_type="general-purpose", model="sonnet", prompt=prompt), prompt)

    def test_undecodable_agent_file_is_skipped_not_fatal(self):
        cwd, home = os.path.join(self.state, "proj"), os.path.join(self.state, "home")
        folder = os.path.join(cwd, ".claude", "agents")
        self.write_agent(folder, "good", "sonnet")
        with open(os.path.join(folder, "bad.md"), "wb") as f:
            f.write(b"---\nname: bad\nmodel: \xff\xfe\n---\n")
        models = agent_guard.agent_models(self.make_plugin("3.9.0", {"scout": "haiku"}), cwd, home)
        self.assertEqual(models["good"], "sonnet")
        self.assertNotIn("bad", models)

    def test_bare_name_follows_project_user_plugin_priority(self):
        cwd, home = os.path.join(self.state, "proj"), os.path.join(self.state, "home")
        self.write_agent(os.path.join(cwd, ".claude", "agents"), "scout")  # pins no model
        self.write_agent(os.path.join(home, ".claude", "agents"), "worker")  # pins no model
        self.write_agent(os.path.join(home, ".claude", "agents"), "scout", "opus")
        models = agent_guard.agent_models(self.make_plugin("3.9.0", {"scout": "haiku", "worker": "sonnet"}), cwd, home)
        self.assertIsNone(models["scout"])  # the project agent, not the user or plugin one
        self.assertIsNone(models["worker"])  # the user agent, not the plugin one
        self.assertEqual(models["orchestrator:scout"], "haiku")
        self.assertEqual(models["orchestrator:worker"], "sonnet")

    def write_agent(self, folder, name, model=None):
        os.makedirs(folder, exist_ok=True)
        line = f"model: {model}\n" if model else ""
        with open(os.path.join(folder, name + ".md"), "w") as f:
            f.write(f"---\nname: {name}\ndescription: x\n{line}---\nbody\n")

    def test_project_user_and_other_plugin_agents_count_as_pinned(self):
        cwd, home = os.path.join(self.state, "proj"), os.path.join(self.state, "home")
        self.write_agent(os.path.join(cwd, ".claude", "agents"), "proj-agent", "sonnet")
        self.write_agent(os.path.join(home, ".claude", "agents"), "user-agent", "haiku")
        for v in ("1.9.0", "1.10.0"):
            root = os.path.join(home, ".claude", "plugins", "cache", "mk", "other", v)
            os.makedirs(os.path.join(root, ".claude-plugin"))
            with open(os.path.join(root, ".claude-plugin", "plugin.json"), "w") as f:
                json.dump({"name": "other"}, f)
            self.write_agent(os.path.join(root, "agents"), "old-only" if v == "1.9.0" else "newest", "opus")
        pinned = agent_guard.pinned_agents(self.make_plugin("3.9.0", {"scout": "haiku"}), cwd, home)
        self.assertTrue({"proj-agent", "user-agent", "other:newest", "newest", "orchestrator:scout"} <= pinned)
        self.assertNotIn("old-only", pinned)  # only the newest version is read

    def test_unknown_type_allowed_defined_unpinned_and_builtin_need_model(self):
        models = {"mine": None, "pinned": "sonnet"}
        def deny(kind, **ti):
            data = {"tool_name": "Agent", "tool_input": dict(subagent_type=kind, **ti)}
            return agent_guard.decide(data, {"writing_agents": []}, models)
        self.assertEqual(deny("never-heard-of-it"), [])
        self.assertEqual(deny("pinned"), [])
        self.assertEqual(deny("mine", model="haiku"), [])
        for kind in ("mine", "general-purpose", "Explore", "Plan"):
            reasons = deny(kind)
            self.assertEqual(len(reasons), 1, kind)
            self.assertNotIn("override", reasons[0])

    def write_settings(self, text):
        os.makedirs(os.path.join(self.nohome, ".claude"), exist_ok=True)
        with open(os.path.join(self.nohome, ".claude", "orchestrator-settings.json"), "w") as f:
            f.write(text)

    def test_handoff_name_as_agent_model_denied(self):
        self.write_settings('{"models": {"worker": "athena"}, "handoff": {"name": "athena", "skill": "athena-handoff"}}')
        r = self.go(subagent_type="Explore", model="athena", prompt="x")
        self.assertEqual(r["permissionDecision"], "deny")
        self.assertIn("athena-handoff", r["permissionDecisionReason"])
        self.assertIn('fallback model "sonnet"', r["permissionDecisionReason"])
        self.assertIsNone(self.go(subagent_type="Explore", model="opus", prompt="x"))

    def test_missing_model_reason_names_the_role_models_from_settings(self):
        self.write_settings('{"models": {"worker": "claude-test"}}')
        reason = self.go(subagent_type="Explore", prompt="x")["permissionDecisionReason"]
        self.assertIn("worker claude-test", reason)
        self.assertIn("review sonnet", reason)

    def test_broken_settings_deny_loudly(self):
        self.write_settings("{broken")
        r = self.go(subagent_type="Explore", prompt="x")
        self.assertEqual(r["permissionDecision"], "deny")
        self.assertIn("model settings are broken", r["permissionDecisionReason"])
        self.assertIn("orchestrator-settings.json", r["permissionDecisionReason"])

    def test_broken_settings_allow_an_explicit_model(self):
        self.write_settings("{broken")
        self.assertIsNone(self.go(subagent_type="Explore", model="haiku", prompt="x"))
        self.assertIsNone(self.go(subagent_type="orchestrator:scout", prompt="x"))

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
        script = os.path.join(stop_watch.SCRIPTS, "worktree_sweep.py")
        self.assertEqual(lines, ["PR #2: failed check, conflict",
                                 f"2 removable worktree(s): run python3 -I {script} --apply"])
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

    def run_with_scripts(self, pr_text, wt_text):
        old = stop_watch.run_script
        stop_watch.run_script = lambda name, args: pr_text if name == "pr_watch.py" else wt_text
        old_in, buf, old_out = sys.stdin, io.StringIO(), sys.stdout
        sys.stdin, sys.stdout = io.StringIO(json.dumps({"session_id": "s1"})), buf
        try:
            stop_watch.main()
        finally:
            stop_watch.run_script, sys.stdin, sys.stdout = old, old_in, old_out
        return buf.getvalue()

    def age_state(self):
        path = os.path.join(self.state, "stop_watch.json")
        st = json.load(open(path))
        st["s1"]["ts"] -= 700
        json.dump(st, open(path, "w"))

    def test_partial_alert_never_repeats_and_a_fuller_list_alerts(self):
        self.mark()
        pr = "#2 OPEN merge=CONFLICTING checks=SUCCESS review=NONE\n"
        self.assertIn("PR #2", self.run_with_scripts(pr, None))  # the sweep timed out
        self.age_state()
        self.assertEqual(self.run_with_scripts(pr, None), "")  # same partial content
        self.age_state()
        self.assertIn("removable", self.run_with_scripts(pr, "worktree sweep (dry run): 1 removable, 0 kept"))

    def test_failed_scripts_never_change_the_stored_hash(self):
        self.mark()
        pr = "#2 OPEN merge=CONFLICTING checks=SUCCESS review=NONE\n"
        self.assertIn("PR #2", self.run_with_scripts(pr, ""))
        path = os.path.join(self.state, "stop_watch.json")
        stored = json.load(open(path))["s1"]["hash"]
        self.age_state()
        self.assertEqual(self.run_with_scripts(None, None), "")  # both scripts failed: no lines
        self.assertEqual(json.load(open(path))["s1"]["hash"], stored)
        self.age_state()
        self.assertEqual(self.run_with_scripts(pr, ""), "")  # the same full alert does not repeat

    def test_problem_that_returns_alerts_again(self):
        self.mark()
        pr = "#2 OPEN merge=CONFLICTING checks=SUCCESS review=NONE\n"
        self.assertIn("PR #2", self.run_with_scripts(pr, ""))
        self.age_state()
        self.assertEqual(self.run_with_scripts("", ""), "")  # quiet: the hash is cleared
        self.assertEqual(json.load(open(os.path.join(self.state, "stop_watch.json")))["s1"]["hash"], "")
        self.age_state()
        self.assertIn("PR #2", self.run_with_scripts(pr, ""))

    def test_state_written_atomically_and_old_sessions_pruned(self):
        self.mark()
        path = os.path.join(self.state, "stop_watch.json")
        with open(path, "w") as f:
            json.dump({"old": {"ts": time.time() - 8 * 86400, "hash": "x"}}, f)
        self.run_with_scripts("", "")
        self.assertEqual(sorted(json.load(open(path))), ["s1"])
        self.assertEqual([n for n in os.listdir(self.state) if n.startswith(".tmp-")], [])

    def test_quiet_stop_hook_active_no_marker_and_switch(self):
        self.assertEqual(self.run_main({"session_id": "s1"}, ["x"]), "")  # no marker
        self.mark()
        self.assertEqual(self.run_main({"session_id": "s1", "stop_hook_active": True}, ["x"]), "")
        self.assertEqual(self.run_main({"session_id": "s1"}, []), "")
        self.config(stop_watch=False)
        self.assertEqual(self.run_main({"session_id": "s1"}, ["x"]), "")

    def test_script_exit_zero_on_real_run(self):
        # gh and lsof are fakes on PATH: no network, no real process table
        bindir = os.path.join(self.state, "fakebin")
        os.makedirs(bindir)
        for name in ("gh", "lsof"):
            with open(os.path.join(bindir, name), "w") as f:
                f.write("#!/bin/sh\nexit 1\n")
            os.chmod(os.path.join(bindir, name), 0o755)
        self.env["PATH"] = bindir + os.pathsep + self.env["PATH"]
        self.mark()
        rc, out = self.run_hook("stop_watch.py", {"session_id": "s1"})
        self.assertEqual((rc, out), (0, ""))


class ReportCheck(Base):
    def transcript(self, tool_uses=(), text=""):
        """An agent transcript file with the given tool calls and a final text."""
        path = os.path.join(self.state, f"agent{len(os.listdir(self.state))}.jsonl")
        recs = [{"message": {"role": "assistant", "content": [{"type": "tool_use", "name": n, "input": i}]}}
                for n, i in tool_uses]
        recs.append({"message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
        with open(path, "w") as f:
            f.write("\n".join(json.dumps(r) for r in recs) + "\n")
        return path

    def go(self, text, sid="s1", **extra):
        self.mark()
        payload = {"session_id": sid, "hook_event_name": "SubagentStop", "last_assistant_message": text}
        payload.update(extra)
        rc, out = self.run_hook("report_check.py", payload)
        self.assertEqual(rc, 0)
        return json.loads(out) if out else None

    def worker(self, text, tools=(("Edit", {"file_path": "a.py"}),), agent_type="orchestrator:worker", **extra):
        return self.go(text, agent_type=agent_type, agent_transcript_path=self.transcript(tools, text), **extra)

    GOOD = "Done. Committed 1a2b3c4 on the branch.\nunit tests: exit 0\nlint: exit code 0\n" + "x" * 20
    NO_CHECKS = "Changed the parser and kept the old behavior for empty input. All good, ready for review."

    def test_ok_report_is_silent(self):
        self.assertIsNone(self.worker(self.GOOD))

    def test_missing_checks_blocks_after_an_edit(self):
        for tool in ("Edit", "Write", "NotebookEdit"):
            r = self.worker(self.NO_CHECKS, tools=((tool, {}),))
            self.assertEqual(r["decision"], "block", tool)
            self.assertIn("exit code", r["reason"])

    def test_git_commit_command_counts_as_evidence(self):
        r = self.worker(self.NO_CHECKS, tools=(("Bash", {"command": "git -C x commit -m y"}),))
        self.assertEqual(r["decision"], "block")
        self.assertIsNone(self.worker(self.NO_CHECKS, tools=(("Bash", {"command": "git status"}),)))

    def test_text_patterns_are_not_evidence(self):
        # the text names a commit and a worktree path, but the agent never edited or committed
        text = "Looked at commit 1a2b3c4 under .claude/worktrees/w and found nothing to change here."
        self.assertIsNone(self.worker(text, tools=(("Read", {}),)))

    def test_unknown_agent_type_is_never_judged(self):
        self.assertIsNone(self.go(self.NO_CHECKS + " I ran /code-review.",
                                  agent_transcript_path=self.transcript((("Edit", {}),), self.NO_CHECKS)))

    def test_read_command_git_show_is_not_a_commit(self):
        for cmd in ("git show HEAD --stat", "git log --grep commit", "git -C x show commit"):
            self.assertIsNone(self.worker(self.NO_CHECKS, tools=(("Bash", {"command": cmd}),)), cmd)
        self.assertEqual(self.worker(self.NO_CHECKS, tools=(("Bash", {"command": "cd x && git commit -m y"}),))["decision"], "block")

    def test_claim_by_non_writer_or_without_change_passes(self):
        claim = "I ran /code-review and it found no issues in the diff."
        self.assertIsNone(self.worker(claim, agent_type="orchestrator:scout"))
        self.assertIsNone(self.worker(claim, tools=(("Read", {}),)))

    def test_short_report_still_gets_the_claim_check(self):
        r = self.worker("I ran /code-review: clean.")
        self.assertEqual(r["decision"], "block")
        self.assertNotIn("exit code", r["reason"])

    def test_read_only_types_skipped(self):
        for kind in ("orchestrator:scout", "Explore", "Plan", "claude-code-guide", "statusline-setup"):
            self.assertIsNone(self.worker(self.NO_CHECKS, agent_type=kind), kind)

    def test_type_outside_writing_agents_skipped(self):
        self.assertIsNone(self.worker(self.NO_CHECKS, agent_type="my-reviewer"))
        self.config(writing_agents=["my-reviewer"])
        self.assertEqual(self.worker(self.NO_CHECKS, agent_type="my-reviewer")["decision"], "block")

    def test_code_review_claims_block(self):
        for claim in ("I ran /code-review and it came back clean.", "Ran /code-review, nothing found.",
                      "code review: done", "code-review: passed",
                      "I ran /code-review and it found no issues.", "I have run /code-review; it came back with no findings.",
                      "/code-review found nothing to fix.", "We already ran code review and nothing is left."):
            r = self.worker(self.GOOD + "\n" + claim)
            self.assertEqual(r["decision"], "block", claim)
            self.assertIn("/code-review", r["reason"])

    def test_plans_and_requests_about_code_review_pass(self):
        for plan in ("The orchestrator will run /code-review before the PR.", "Please run /code-review on the diff.",
                     "Next step: /code-review (not run by me).", "I did not run /code-review; the orchestrator does.", "I didn't run /code-review.",
                     "I ran the tests and did not run /code-review.", "I haven't run /code-review yet."):
            self.assertIsNone(self.worker(self.GOOD + "\n" + plan), plan)

    def test_honest_reports_about_a_review_pass(self):
        for text in ("I ran lint (exit 0); /code-review is left for the orchestrator.",
                     "Fixed the 3 problems the code review found.",
                     "Addressed every finding that /code-review reported on the PR.",
                     "The orchestrator's code review found two bugs; both are fixed.",
                     "The orchestrator's /code-review found no blockers.",
                     "Your /code-review found nothing to fix.",
                     "The orchestrator /code-review came back clean."):
            self.assertIsNone(self.worker(self.GOOD + "\n" + text), text)
        for claim in ("I ran /code-review.", "/code-review passed with no findings.",
                      "I ran lint, tests and /code-review.",
                      "I ran pytest on test_a.py and /code-review.", "I ran lint v1.2 then /code-review.",
                      "I ran tests (exit 0). Then I ran /code-review."):
            self.assertEqual(self.worker(self.GOOD + "\n" + claim)["decision"], "block", claim)

    def test_parent_transcript_is_never_read(self):
        parent = self.transcript((("Edit", {}),), "committed everything but no checks are named in this text")
        r = self.go(self.NO_CHECKS, agent_type="orchestrator:worker", transcript_path=parent)
        self.assertIsNone(r)  # no agent transcript: no evidence of a change; the parent file is ignored
        r = self.go("I ran /code-review and it was clean, long enough to count as a report.",
                    agent_type="orchestrator:worker", transcript_path=parent)
        self.assertIsNone(r)  # judged only from the agent's own transcript

    def test_no_transcript_and_no_message_exits_silently(self):
        self.assertIsNone(self.go("", agent_type="orchestrator:worker"))

    def test_stop_hook_active_never_blocks(self):
        self.assertIsNone(self.worker(self.NO_CHECKS, stop_hook_active=True))

    def test_switch_off(self):
        self.config(report_check=False)
        self.assertIsNone(self.worker(self.NO_CHECKS))

    def test_no_marker_is_silent(self):
        rc, out = self.run_hook("report_check.py", {"session_id": "zz", "agent_type": "orchestrator:worker",
                                                    "agent_transcript_path": self.transcript((("Edit", {}),), self.NO_CHECKS)})
        self.assertEqual((rc, out), (0, ""))

    def test_marker_matched_by_parent_transcript_name(self):
        self.mark("parent1")
        payload = {"session_id": "other", "transcript_path": "/x/parent1.jsonl", "agent_type": "orchestrator:worker",
                   "agent_transcript_path": self.transcript((("Edit", {}),), self.NO_CHECKS)}
        rc, out = self.run_hook("report_check.py", payload)
        self.assertEqual(json.loads(out)["decision"], "block")

    def test_reads_handback_message_in_agent_transcript(self):
        path = os.path.join(self.state, "agent.jsonl")
        rec = {"message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Edit", "input": {}},
            {"type": "text", "text": "Finished."},
            {"type": "tool_use", "name": "SubagentHandback",
             "input": {"message": "Committed 1a2b3c4 on the branch, all done and pushed upstream."}}]}}
        with open(path, "w") as f:
            f.write(json.dumps(rec) + "\n")
        r = self.go("", agent_type="orchestrator:worker", agent_transcript_path=path)
        self.assertEqual(r["decision"], "block")

    def test_worktree_with_commits_counts_as_changed(self):
        repo = os.path.join(self.state, "r", ".claude", "worktrees", "w")
        os.makedirs(repo)
        git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
        text = "Updated the parser as asked, everything is in place and ready now."
        self.assertEqual(self.go(text, agent_type="orchestrator:worker", cwd=repo)["decision"], "block")
        self.assertIsNone(self.go(text, agent_type="orchestrator:worker", cwd=self.state))


class WorkerLimits(Base):
    def call(self, agent_id="a1", agent_type="orchestrator:worker", sid="s1", **extra):
        payload = {"session_id": sid, "tool_name": "Bash", "agent_id": agent_id, "agent_type": agent_type}
        payload.update(extra)
        rc, out = self.run_hook("worker_limits.py", payload)
        self.assertEqual(rc, 0)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else None

    def state_file(self):
        return os.path.join(self.state, "worker_limits.json")

    def test_limits_defaults_env_and_config(self):
        self.assertEqual(worker_limits.limits({}, {}), (60, 45))
        self.assertEqual(worker_limits.limits({"worker_max_calls": 10, "worker_max_minutes": 5}, {}), (10, 5))
        env = {"ORCHESTRATOR_WORKER_MAX_CALLS": "7", "ORCHESTRATOR_WORKER_MAX_MINUTES": "x"}
        self.assertEqual(worker_limits.limits({"worker_max_calls": 10, "worker_max_minutes": 5}, env), (7, 5))
        self.assertEqual(worker_limits.limits({"worker_max_calls": -3}, {}), (60, 45))

    def test_silent_below_limit_then_warns_at_call_limit(self):
        self.mark()
        self.config(worker_max_calls=3)
        self.assertIsNone(self.call())
        self.assertIsNone(self.call())
        msg = self.call()
        self.assertIn("Worker limit reached (3 tool calls of 3", msg)
        self.assertIn("WIP:", msg)
        self.assertIn("handoff note", msg)

    def test_repeats_every_five_calls_only(self):
        self.mark()
        self.config(worker_max_calls=1)
        self.assertIsNotNone(self.call())
        for _ in range(4):
            self.assertIsNone(self.call())
        self.assertIsNotNone(self.call())

    def test_time_limit(self):
        self.mark()
        self.config(worker_max_minutes=10)
        self.assertIsNone(self.call())
        with open(self.state_file()) as f:
            state = json.load(f)
        state["a1"]["start"] -= 11 * 60
        with open(self.state_file(), "w") as f:
            json.dump(state, f)
        self.assertIn("Worker limit reached", self.call())

    def test_agents_count_separately(self):
        self.mark()
        self.config(worker_max_calls=2)
        self.assertIsNone(self.call("a1"))
        self.assertIsNone(self.call("a2"))
        self.assertIsNotNone(self.call("a1"))

    def test_env_overrides_config(self):
        self.mark()
        self.config(worker_max_calls=50)
        self.env["ORCHESTRATOR_WORKER_MAX_CALLS"] = "1"
        self.assertIsNotNone(self.call())

    def test_skips_main_thread_read_only_unmarked_and_switched_off(self):
        self.config(worker_max_calls=1)
        self.assertIsNone(self.call())  # no marker
        self.mark()
        self.assertIsNone(self.call(agent_id=""))  # main thread
        self.assertIsNone(self.call(agent_type="orchestrator:scout"))
        self.assertIsNone(self.call(agent_type=None))
        self.assertFalse(os.path.exists(self.state_file()))
        self.config(worker_max_calls=1, worker_limits=False)
        self.assertIsNone(self.call())

    def test_old_agents_dropped_and_bad_state_tolerated(self):
        self.mark()
        with open(self.state_file(), "w") as f:
            json.dump({"old": {"start": 1, "calls": 99, "notified": 0, "seen": 1}, "junk": 5}, f)
        self.call()
        with open(self.state_file()) as f:
            self.assertEqual(list(json.load(f)), ["a1"])
        with open(self.state_file(), "w") as f:
            f.write("not json")
        self.assertIsNone(self.call())

    def run_hook_err(self, payload):
        out = subprocess.run([sys.executable, os.path.join(HERE, "worker_limits.py")], input=json.dumps(payload),
                             capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(out.returncode, 0)
        return out.stderr

    def load(self):
        with open(self.state_file()) as f:
            return json.load(f)

    def test_corrupt_file_starts_fresh_with_one_warning(self):
        self.mark()
        with open(self.state_file(), "w") as f:
            f.write("{broken")
        payload = {"session_id": "s1", "tool_name": "Bash", "agent_id": "a1", "agent_type": "orchestrator:worker"}
        self.assertIn("unreadable", self.run_hook_err(payload))
        self.assertEqual(self.load()["a1"]["calls"], 1)
        self.assertEqual(self.run_hook_err(payload), "")  # the file is whole again: no second warning
        self.assertEqual(self.load()["a1"]["calls"], 2)

    def test_wrong_shape_entry_resets_only_that_entry(self):
        self.mark()
        now = time.time()
        good = {"start": now, "calls": 7, "notified": 0, "seen": now}
        with open(self.state_file(), "w") as f:
            json.dump({"a1": {"start": now, "calls": "7", "notified": 0, "seen": now}, "a2": good,
                       "a3": {"start": now, "calls": 1, "notified": 0, "seen": "x"}}, f)
        payload = {"session_id": "s1", "tool_name": "Bash", "agent_id": "a1", "agent_type": "orchestrator:worker"}
        err = self.run_hook_err(payload)
        self.assertIn("reset 2 bad entries: a1, a3", err)
        state = self.load()
        self.assertEqual(state["a1"]["calls"], 1)
        self.assertEqual(state["a2"], good)
        self.assertNotIn("a3", state)

    def test_two_writers_lose_no_counts(self):
        path = self.state_file()
        n = 40

        def writer():
            for _ in range(n):
                worker_limits.count_call(path, "a1", 10 ** 6, 10 ** 6, timeout=30)

        threads = [threading.Thread(target=writer) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.load()["a1"]["calls"], 2 * n)

    def test_two_processes_lose_no_counts(self):
        n = 25
        code = ("import sys; sys.path.insert(0, %r); import worker_limits\n"
                "for _ in range(%d): worker_limits.count_call(%r, 'a1', 10 ** 6, 10 ** 6, timeout=30)"
                % (HERE, n, self.state_file()))
        procs = [subprocess.Popen([sys.executable, "-c", code], env=self.env) for _ in range(2)]
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0)
        self.assertEqual(self.load()["a1"]["calls"], 2 * n)

    def test_lock_timeout_skips_the_call(self):
        path = self.state_file()
        with guard_lib.file_lock(path + ".lock", 1) as held:
            self.assertTrue(held)
            self.assertIsNone(worker_limits.count_call(path, "a1", 1, 1, timeout=0.05))
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(worker_limits.count_call(path, "a1", 2, 100))
        self.assertEqual(self.load()["a1"]["calls"], 1)


class WorkerHardStop(Base):
    def seed(self, calls, stop_at=None, start_ago=0):
        entry = {"start": time.time() - start_ago, "calls": calls, "notified": 0, "seen": time.time()}
        if stop_at is not None:
            entry["stop_at"] = stop_at
        with open(os.path.join(self.state, "worker_limits.json"), "w") as f:
            json.dump({"a1": entry}, f)

    def pre(self, tool="Read", command=None, agent_id="a1", agent_type="orchestrator:worker"):
        payload = {"session_id": "s1", "tool_name": tool, "agent_id": agent_id, "agent_type": agent_type,
                   "tool_input": {"command": command} if command else {}}
        rc, out = self.run_pre(payload)
        self.assertEqual(rc, 0)
        return json.loads(out)["hookSpecificOutput"] if out else None

    def run_pre(self, payload):
        out = subprocess.run([sys.executable, os.path.join(HERE, "worker_limits.py"), "--pre"],
                             input=json.dumps(payload), capture_output=True, text=True, env=self.env, timeout=30)
        return out.returncode, out.stdout

    def setUp(self):
        super().setUp()
        self.mark()
        self.config(worker_max_calls=5, worker_grace=3)

    def test_under_the_limit_everything_is_allowed(self):
        self.assertIsNone(self.pre())  # no state yet
        self.seed(4)
        self.assertIsNone(self.pre("Edit"))

    def test_past_the_limit_a_normal_tool_is_denied(self):
        self.seed(5, stop_at=5)
        for tool in ("Read", "Edit", "Agent"):
            r = self.pre(tool)
            self.assertEqual(r["permissionDecision"], "deny")
            self.assertIn("user's own orchestrator settings", r["permissionDecisionReason"])
            self.assertIn("git push", r["permissionDecisionReason"])
        self.assertEqual(self.pre("Bash", "npm test")["permissionDecision"], "deny")

    def test_wrap_up_is_allowed_during_the_grace(self):
        self.seed(6, stop_at=5)
        for cmd in ("git status", "git add -A && git commit -m 'WIP: x'", "git push origin feature/x",
                    "git -C /tmp/w log --oneline", "git diff", 'gh pr comment 3 --body "done; left: x | y"',
                    "gh issue comment 4 --body-file note.md", "cd /tmp/w && git push -u origin HEAD",
                    "gh issue create --title x --body y", "git status # done",
                    'gh pr comment 3 --body "Done: x\nLeft: y\nNext: z"', "git add -A &&\ngit commit -m x"):
            self.assertIsNone(self.pre("Bash", cmd), cmd)
        self.assertIsNone(self.pre("mcp__kanzo__update_task"))
        self.assertIsNone(self.pre("mcp__github__add_issue_comment"))
        self.assertIsNone(self.pre("SubagentHandback"))
        for tool in ("mcp__commenter__drop_database", "mcp__github__delete_comment", "mcp__x__update_task_status_y"):
            self.assertEqual(self.pre(tool)["permissionDecision"], "deny", tool)

    def test_hidden_or_unsafe_commands_are_denied_during_the_grace(self):
        self.seed(6, stop_at=5)
        for cmd in ("git push --force origin x", "git push -f", "git push origin +main", "git status; rm -rf x",
                    "git status && curl http://x", "git log | sh", "git diff > f", "git status $(rm x)",
                    "git status `id`", "git reset --hard", "gh pr merge 3", "gh api -X DELETE /x", "git status &",
                    "git status a#b; rm -rf x", "git push --forc origin x", "git push --force-w origin x",
                    "git push -uf origin x", "git push origin :main", "git push -d origin x",
                    "git push --delete origin x", "git push --mirror", "git push --receive-pack=sh origin x",
                    "git push --exec=sh origin x", "git -c core.sshCommand=sh push origin x",
                    "FOO=1 git push origin x", "git status\nrm x", "git status &&\nrm x", "git status |\nsh",
                    "git diff --output=f", "git log --output f"):
            self.assertEqual(self.pre("Bash", cmd)["permissionDecision"], "deny", cmd)

    def test_everything_is_denied_after_the_grace(self):
        self.seed(8, stop_at=5)
        for tool, cmd in (("Bash", "git status"), ("Bash", "git push origin x"), ("SubagentHandback", None),
                          ("mcp__kanzo__update_task", None), ("Read", None)):
            r = self.pre(tool, cmd)
            self.assertEqual(r["permissionDecision"], "deny", tool)
            self.assertIn("final", r["permissionDecisionReason"])

    def test_time_limit_also_stops(self):
        self.config(worker_max_minutes=10)
        self.seed(2, start_ago=11 * 60)
        self.assertEqual(self.pre("Read")["permissionDecision"], "deny")
        self.assertIsNone(self.pre("Bash", "git status"))

    def test_post_hook_records_stop_at_and_denials_do_not_burn_the_grace(self):
        for _ in range(5):
            self.assertIsNone(self.pre())
            rc, _ = self.run_hook("worker_limits.py", {"session_id": "s1", "tool_name": "Read", "agent_id": "a1",
                                                       "agent_type": "orchestrator:worker"})
        for _ in range(6):
            self.assertEqual(self.pre("Read")["permissionDecision"], "deny")  # denied calls are not counted
        rc, _ = self.run_hook("worker_limits.py", {"session_id": "s1", "tool_name": "Bash", "agent_id": "a1",
                                                   "agent_type": "orchestrator:worker",
                                                   "hook_event_name": "PostToolUseFailure"})
        with open(os.path.join(self.state, "worker_limits.json")) as f:
            self.assertEqual(json.load(f)["a1"]["calls"], 6)  # a failed call is counted
        self.assertIsNone(self.pre("Bash", "git commit -m x"))

    def test_main_thread_read_only_agents_and_switches_are_never_denied(self):
        self.seed(50, stop_at=5)
        self.assertIsNone(self.pre(agent_id=""))
        self.assertIsNone(self.pre(agent_type="orchestrator:scout"))
        self.config(worker_max_calls=5, worker_hard_stop=False)
        self.assertIsNone(self.pre())
        self.config(worker_max_calls=5, worker_limits=False)
        self.assertIsNone(self.pre())


if __name__ == "__main__":
    unittest.main()
