"""Tests for the orchestrator command hooks. Run: cd plugins/orchestrator/hooks && python3 -m unittest"""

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
import guard_lib  # noqa: E402
import report_check  # noqa: E402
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


ATHENA_SETTINGS = {"models": {"worker": "athena"}, "handoff": {"name": "athena", "skill": "athena-handoff"}}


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

    def test_sweep_sh_names_the_rescue_branches(self):
        repo, out = self.sweep_sh({})
        self.assertNotIn("rescue", out.stdout)
        git = ["git", "-C", repo, "-c", "user.name=T", "-c", "user.email=t@example.com"]
        for n in range(1, 5):
            env = dict(os.environ, GIT_COMMITTER_DATE="@%d +0000" % (1700000000 + n))
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "c"], check=True, env=env)
            subprocess.run([*git, "branch", "rescue/agent-a%d" % n], check=True)
        _, out = self.sweep_sh({})
        (line,) = [ln for ln in out.stdout.splitlines() if "rescued work" in ln]
        self.assertIn("4 rescue/* branches", line)
        self.assertIn("rescue/agent-a4, rescue/agent-a3, rescue/agent-a2", line)
        self.assertNotIn("rescue/agent-a1", out.stdout)  # not listed as unpushed work either
        self.assertIn("git show --stat rescue/agent-a4, and look for secrets before you push", line)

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
    def go(self, agent_id=None, **ti):
        self.mark()
        payload = dict(agent_payload(**ti), cwd=self.state)
        if agent_id:
            payload["agent_id"] = agent_id
        rc, out = self.run_hook("agent_guard.py", payload)
        self.assertEqual(rc, 0)
        return json.loads(out)["hookSpecificOutput"] if out else None

    def deny(self, prompt, **ti):
        """The deny text for a start with this prompt, or None when it is allowed.
        The type is a read-only one unless the test names another."""
        ti.setdefault("subagent_type", "Explore")
        r = self.go(prompt=prompt, **ti)
        if r is None:
            return None
        self.assertEqual(r["permissionDecision"], "deny")
        return r["permissionDecisionReason"]

    def write_settings(self, content):
        os.makedirs(os.path.join(self.nohome, ".claude"), exist_ok=True)
        with open(os.path.join(self.nohome, ".claude", "orchestrator-settings.json"), "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def test_right_role_and_model_is_allowed(self):
        self.assertIsNone(self.deny("Role: review", model="sonnet"))
        self.assertIsNone(self.deny("Role: lookup\nFind x", model="haiku", subagent_type="orchestrator:scout"))

    def test_role_model_mismatch(self):
        self.assertIn('role "review" uses model "sonnet"', self.deny("Role: review", model="opus"))

    def test_missing_model_denied_even_for_a_pinned_agent(self):
        reason = self.deny("Role: lookup", subagent_type="orchestrator:scout")
        self.assertIn('set `model` to "haiku"', reason)

    def test_model_id_in_settings_matches_its_alias(self):
        self.write_settings({"models": {"worker": "claude-opus-5-6"}})
        self.assertIsNone(self.deny("Role: worker", model="opus"))
        self.assertIn('role "worker" uses model "opus"', self.deny("Role: worker", model="sonnet"))

    def test_missing_role_lists_roles(self):
        self.write_settings({"models": {"docs": "claude-haiku-4-5", "worker": "athena"},
                             "handoff": {"name": "athena", "skill": "athena-handoff"}})
        reason = self.deny("Fix the bug", model="sonnet")
        self.assertIn("Role: <", reason)
        for text in ("docs haiku", "review sonnet", "advisor fable", "worker sonnet (handoff first: athena-handoff)"):
            self.assertIn(text, reason)

    def test_role_line_only_in_the_first_five_lines(self):
        self.assertIsNone(self.deny("a\nb\nc\nd\n  ROLE :  Review  ", model="sonnet"))
        self.assertIn("Role: <", self.deny("a\nb\nc\nd\ne\nRole: review", model="sonnet"))
        self.assertIn("Role: <", self.deny("Your Role: review", model="sonnet"))

    def test_unknown_role(self):
        reason = self.deny("Role: builder", model="sonnet")
        self.assertIn('unknown role "builder"', reason)
        self.assertIn("worker sonnet", reason)
        self.assertIn('unknown role ""', self.deny("Role:", model="sonnet"))

    def test_subagent_role_line_counts_only_for_a_known_role(self):
        for prompt in ("Role: You are a security reviewer", "Role: builder", "Role:",
                       "Role: worker (fix round)", "Role: a reviewer\nRole: a critic"):
            self.assertIsNone(self.deny(prompt, agent_id="a1"), prompt)
        prose = "Role: You are a security reviewer\nRole: review"
        self.assertIsNone(self.deny(prose, model="sonnet", agent_id="a1"))
        self.assertIn('role "review" uses model "sonnet"', self.deny(prose, model="opus", agent_id="a1"))
        self.assertIn("2 different `Role:` lines", self.deny("Role: review\nRole: fix", agent_id="a1"))

    def test_two_different_role_lines_denied(self):
        self.assertIsNone(self.deny("Role: review\nrole: review", model="sonnet"))
        self.assertIn("2 different `Role:` lines", self.deny("Role: review\nRole: fix", model="sonnet"))

    def test_handed_off_role(self):
        self.write_settings(ATHENA_SETTINGS)
        self.assertIn('load the skill "athena-handoff"', self.deny("Role: worker", model="sonnet"))
        self.assertIsNone(self.deny("Role: worker\nHandoff failed: needs MCP", model="sonnet"))
        self.assertIsNone(self.deny("Role: worker\n  handoff FAILED:  needs MCP  ", model="sonnet"))
        self.assertIn('role "worker" uses model "sonnet"',
                      self.deny("Role: worker\nHandoff failed: needs MCP", model="opus"))

    def test_handoff_failed_needs_a_reason_in_the_first_five_lines(self):
        self.write_settings(ATHENA_SETTINGS)
        for prompt in ("Role: worker\nHandoff failed:  ", "Role: worker\nHandoff failed:\nneeds MCP",
                       "Role: worker\n\n\n\n\nHandoff failed: needs MCP"):
            self.assertIn('load the skill "athena-handoff"', self.deny(prompt, model="sonnet"), prompt)

    def test_handoff_name_as_agent_model_denied(self):
        self.write_settings(ATHENA_SETTINGS)
        for extra in ({}, {"agent_id": "a1"}):
            reason = self.deny("Role: worker", model="athena", **extra)
            self.assertIn('"athena" is a handoff worker', reason)
            self.assertIn('load the skill "athena-handoff"', reason)
            self.assertIn('"sonnet"', reason)
        reason = self.deny("x", model="athena", agent_id="a1")
        self.assertIn('"athena" is a handoff worker', reason)
        self.assertNotIn("athena-handoff", reason)

    def test_handoff_name_fix_names_the_model_of_the_role(self):
        self.write_settings({"models": {"docs": "haiku"},
                             "handoff": {"name": "athena", "skill": "athena-handoff", "roles": ["docs"]}})
        reason = self.deny("Role: docs\nHandoff failed: x", model="athena")
        self.assertIn('set `model` to "haiku"', reason)
        self.assertNotIn('"sonnet"', reason)

    def test_handoff_skill_is_offered_only_for_a_handed_off_role(self):
        self.write_settings(ATHENA_SETTINGS)
        for role, model in (("prReview", "opus"), ("advisor", "fable"), ("review", "sonnet")):
            reason = self.deny("Role: " + role, model="athena")
            self.assertNotIn("athena-handoff", reason, role)
            self.assertIn('set `model` to "%s"' % model, reason)
        for prompt, extra in (("x", {}), ("Role: builder", {}), ("x", {"agent_id": "a1"}),
                              ("Role: worker\nRole: fix", {})):
            reason = self.deny(prompt, model="athena", **extra)
            self.assertIn('"athena" is a handoff worker', reason, prompt)
            self.assertNotIn("athena-handoff\" and follow", reason.split("; ")[0], prompt)
        self.assertIn('load the skill "athena-handoff"', self.deny("Role: worker", model="athena"))

    def test_all_problems_in_one_deny(self):
        self.write_settings(ATHENA_SETTINGS)
        reason = self.deny("Role: worker", model="opus", subagent_type="general-purpose")
        for text in ('role "worker" uses model "sonnet"', 'load the skill "athena-handoff"',
                     "Handoff failed: <reason>", 'isolation "worktree"'):
            self.assertIn(text, reason)
        reason = self.deny("x", subagent_type="fork")
        self.assertIn("fork", reason)
        self.assertIn("Role: <", reason)

    def test_subagent_start_needs_no_role(self):
        for kind in ("Explore", "Plan", "claude-code-guide"):
            self.assertIsNone(self.deny("Review the diff", subagent_type=kind, agent_id="a1"), kind)
        self.assertIn('role "review" uses model "sonnet"', self.deny("Role: review", model="opus", agent_id="a1"))

    def test_fork_denied(self):
        for extra in ({}, {"agent_id": "a1"}):
            self.assertIn("fork", self.deny("Role: worker", subagent_type="fork", model="sonnet", **extra))

    def build(self, prompt, **ti):
        return self.deny(prompt, subagent_type="general-purpose", model="sonnet", **ti)

    def test_writing_type_needs_worktree(self):
        self.assertIn("worktree", self.build("Role: worker\nbuild it"))
        self.assertIsNone(self.build("Role: worker\nbuild it", isolation="worktree"))

    def test_subagent_helper_shares_the_tree_of_its_parent(self):
        for prompt in ("Review the diff", "Role: worker\nbuild it"):
            self.assertIsNone(self.build(prompt, agent_id="a1"), prompt)
            self.assertIn("worktree", self.build(prompt), prompt)
        self.write_settings("{broken")
        self.assertIsNone(self.build("Review the diff", agent_id="a1"))

    def test_read_only_brief_exempts_without_background(self):
        for extra in ({}, {"run_in_background": True}):
            self.assertIsNone(self.build("Role: worker\nRead-only. List files.", **extra))
        self.assertIsNotNone(self.build("Role: worker\nFix it."))

    def test_read_only_exemption_only_at_the_start(self):
        for body in ("Fix the bug. Do not touch the read-only config.", "Fix it, then change nothing else.",
                     "Fix it.\nRead-only: the config."):
            self.assertIsNotNone(self.build("Role: worker\n" + body), body)
        for head in ("Role: worker\n", "\n Role: worker\n\nHandoff failed: x\n\n"):
            for body in ("Change nothing. Report the callers.", "  **Read-only**: list files."):
                self.assertIsNone(self.build(head + body), head + body)

    def test_broken_settings_deny_the_main_session(self):
        self.write_settings("{broken")
        for extra in ({"model": "haiku"}, {"subagent_type": "orchestrator:scout"}):
            reason = self.deny("Role: lookup", **extra)
            self.assertIn("model settings are broken", reason)
            self.assertIn("orchestrator-settings.json", reason)
        self.assertIsNone(self.deny("x", subagent_type="Explore", agent_id="a1"))
        self.assertIn("fork", self.deny("x", subagent_type="fork", agent_id="a1"))

    def test_config_writing_agents_and_switch(self):
        self.config(writing_agents=["custom"])
        self.assertIsNone(self.build("Role: worker"))
        self.assertIsNotNone(self.deny("Role: worker", subagent_type="custom", model="sonnet"))
        self.config(agent_guard=False)
        self.assertIsNone(self.deny("x", subagent_type="fork"))

    def test_other_tools_never_blocked(self):
        self.mark()
        rc, out = self.run_hook("agent_guard.py", {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "ls"}})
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
        self.assertIn("Worker limit reached (3 calls of 3", msg)
        self.assertIn("WIP:", msg)
        self.assertIn("handoff note", msg)

    def test_repeats_every_five_calls_only(self):
        self.mark()
        self.config(worker_max_calls=1)
        wrap_up = {"tool_input": {"command": "git status"}}  # past the limit only the wrap-up counts
        self.assertIsNotNone(self.call(**wrap_up))
        for _ in range(4):
            self.assertIsNone(self.call(**wrap_up))
        self.assertIsNotNone(self.call(**wrap_up))

    def test_without_the_hard_stop_every_plain_call_still_counts(self):
        self.mark()
        self.config(worker_max_calls=1, worker_hard_stop=False)
        self.assertIsNotNone(self.call(tool_name="Read"))
        for _ in range(4):
            self.assertIsNone(self.call(tool_name="Read"))
        self.assertIsNotNone(self.call(tool_name="Read"))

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
                                                   "tool_input": {"command": "git push origin x"},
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


class WorkerScripts(Base):
    """Calls made inside one script (nested ids) never count: only the outer call does."""

    def setUp(self):
        super().setUp()
        self.mark()
        self.config(worker_max_calls=3, worker_grace=2)

    def hook(self, tool, call_id, *flags, command="git status"):
        payload = {"session_id": "s1", "tool_name": tool, "tool_use_id": call_id, "agent_id": "a1",
                   "agent_type": "orchestrator:worker", "tool_input": {"command": command}}
        out = subprocess.run([sys.executable, os.path.join(HERE, "worker_limits.py"), *flags],
                             input=json.dumps(payload), capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(out.returncode, 0)
        return json.loads(out.stdout)["hookSpecificOutput"] if out.stdout else None

    def entry(self):
        with open(os.path.join(self.state, "worker_limits.json")) as f:
            return json.load(f)["a1"]

    def age(self, minutes):
        path = os.path.join(self.state, "worker_limits.json")
        state = {"a1": self.entry()}
        state["a1"]["start"] -= minutes * 60
        with open(path, "w") as f:
            json.dump(state, f)

    def test_script_with_nested_calls_counts_as_one(self):
        for prefix in ("repl_", "toolu_cc_"):
            for i in range(5):
                self.assertIsNone(self.hook("Bash", prefix + str(i)))
        self.assertIsNone(self.hook("REPL", "toolu_01a"))
        self.assertEqual(self.entry()["calls"], 1)

    def test_the_poll_after_a_script_is_the_same_call(self):
        self.hook("REPL", "toolu_01a")
        self.hook("Bash", "repl_1")
        self.hook("Poll", "toolu_01b")
        self.assertEqual(self.entry()["calls"], 1)
        self.hook("Poll", "toolu_01c")  # a later wait is its own round trip
        self.assertEqual(self.entry()["calls"], 2)

    def test_plain_calls_count_one_each_and_the_limit_still_stops(self):
        self.assertIsNone(self.hook("Bash", "toolu_01a"))
        self.assertIsNone(self.hook("Read", "toolu_01b"))
        self.assertEqual(self.entry()["calls"], 2)
        self.assertIn("3 calls of 3", self.hook("REPL", "toolu_01c")["additionalContext"])
        self.assertEqual(self.hook("Read", "repl_1", "--pre")["permissionDecision"], "deny")

    def test_time_limit_stops_a_script_that_keeps_calling(self):
        self.hook("Bash", "repl_1")  # a nested call starts the clock
        self.age(46)
        self.assertEqual(self.hook("Read", "repl_2", "--pre")["permissionDecision"], "deny")
        self.assertIn("Worker limit reached", self.hook("Bash", "repl_2")["additionalContext"])
        self.assertIsNone(self.hook("Bash", "repl_3"))  # one message, not one for each nested call
        self.assertEqual((self.entry()["calls"], self.entry()["stop_at"]), (0, 0))
        self.assertIsNone(self.hook("Bash", "repl_4", "--pre", command="git push origin x"))

    def reach_limit(self):
        for i in range(3):
            self.hook("Read", "toolu_01%d" % i)

    def test_past_the_limit_a_script_may_run_the_wrap_up_only(self):
        self.reach_limit()
        self.assertIsNone(self.hook("REPL", "toolu_01r", "--pre"))
        self.assertIsNone(self.hook("Poll", "toolu_01p", "--pre"))
        self.assertIsNone(self.hook("Bash", "repl_1", "--pre", command="git push origin x"))
        for tool, command in (("Edit", ""), ("Bash", "git push --force origin x")):
            self.assertEqual(self.hook(tool, "repl_2", "--pre", command=command)["permissionDecision"], "deny")

    def test_calls_still_running_at_the_limit_leave_the_grace_whole(self):
        self.reach_limit()
        for i in range(12):
            self.hook("Bash", "repl_%d" % i, command="npm test")
        self.assertEqual(self.entry()["calls"], 3)
        self.assertIsNone(self.hook("Bash", "repl_push", "--pre", command="git push origin x"))

    def test_parallel_plain_calls_at_the_limit_leave_the_grace_whole(self):
        self.reach_limit()
        for i in range(10):
            self.assertIsNone(self.hook("Read", "toolu_01x%d" % i))
        for i in range(3):
            self.hook("Bash", "repl_v%d" % i, command="gh pr view 3")
        self.assertEqual(self.entry()["calls"], 3)
        self.assertIsNone(self.hook("Bash", "toolu_01push", "--pre", command="git push origin x"))

    def test_a_wrap_up_script_past_the_limit_costs_one_call(self):
        self.reach_limit()
        self.assertIsNone(self.hook("REPL", "toolu_01r", "--pre"))
        self.hook("REPL", "toolu_01r")
        for i, command in enumerate(("git commit -m x", "git push origin x", "gh pr comment 3 --body x")):
            self.assertIsNone(self.hook("Bash", "repl_%d" % i, "--pre", command=command), command)
            self.hook("Bash", "repl_%d" % i, command=command)
        self.assertIsNone(self.hook("Poll", "toolu_01p", "--pre"))
        self.hook("Poll", "toolu_01p")
        self.assertEqual(self.entry()["calls"], 4)
        self.hook("Poll", "toolu_01q")  # a later Poll counts
        self.assertEqual(self.entry()["calls"], 5)

    def test_the_grace_ends_after_ten_scripts(self):
        self.config(worker_max_calls=3, worker_grace=10)
        self.reach_limit()
        for i in range(10):
            self.assertIsNone(self.hook("REPL", "toolu_01r%d" % i, "--pre"), i)
            self.hook("Bash", "repl_%d" % i)
            self.hook("REPL", "toolu_01r%d" % i)
            self.hook("Poll", "toolu_01p%d" % i)
        self.assertEqual(self.entry()["calls"], 13)
        for tool, call_id in (("REPL", "toolu_01z"), ("Bash", "repl_z"), ("Bash", "toolu_01y")):
            self.assertEqual(self.hook(tool, call_id, "--pre")["permissionDecision"], "deny")

    def test_a_nested_edit_past_the_limit_is_denied(self):
        self.reach_limit()
        self.hook("REPL", "toolu_01r")
        denied = self.hook("Edit", "repl_1", "--pre")
        self.assertEqual(denied["permissionDecision"], "deny")
        self.assertIn("one script", denied["permissionDecisionReason"])
        self.assertIn("denied at once", denied["permissionDecisionReason"])

    def test_the_grace_ends_for_scripts(self):
        self.reach_limit()
        for i in range(2):
            self.assertIsNone(self.hook("REPL", "toolu_01r%d" % i, "--pre"))
            self.hook("REPL", "toolu_01r%d" % i)
        for tool in ("REPL", "Poll"):
            self.assertEqual(self.hook(tool, "toolu_01z", "--pre")["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
