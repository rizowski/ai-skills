"""Tests for settings.py. Run with `python3 -m unittest` in this folder."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import settings  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.project = os.path.join(self.tmp.name, "project")
        os.makedirs(self.home)
        os.makedirs(self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, level, content):
        base = self.home if level == "user" else self.project
        os.makedirs(os.path.join(base, ".claude"), exist_ok=True)
        with open(os.path.join(base, ".claude", settings.FILE_NAME), "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def model(self, role):
        return settings.load(self.project, self.home)["models"][role]


class Merge(Base):
    def test_no_files_gives_the_defaults(self):
        for role, value in settings.DEFAULTS["models"].items():
            self.assertEqual(self.model(role), (value, "default"))
        self.assertEqual(settings.load(self.project, self.home)["handoff"]["skill"], (None, "default"))

    def test_user_overrides_default(self):
        self.write("user", {"models": {"worker": "claude-opus-5-6"}})
        self.assertEqual(self.model("worker"), ("claude-opus-5-6", "user"))
        self.assertEqual(self.model("review"), ("sonnet", "default"))

    def test_project_overrides_user(self):
        self.write("user", {"models": {"worker": "haiku", "fix": "opus"}})
        self.write("project", {"models": {"worker": "opus"}})
        self.assertEqual(self.model("worker"), ("opus", "project"))
        self.assertEqual(self.model("fix"), ("opus", "user"))

    def test_handoff_merges_per_key(self):
        self.write("user", {"handoff": {"skill": "athena-handoff", "roles": ["worker"]}})
        self.write("project", {"handoff": {"roles": ["worker", "lookup"]}})
        h = settings.load(self.project, self.home)["handoff"]
        self.assertEqual(h["skill"], ("athena-handoff", "user"))
        self.assertEqual(h["roles"], (["worker", "lookup"], "project"))

    def test_project_file_is_read_from_the_main_checkout(self):
        subprocess.run(["git", "init", "-q", self.project], check=True)
        sub = os.path.join(self.project, "sub")
        os.makedirs(sub)
        self.write("project", {"models": {"lookup": "sonnet"}})
        self.assertEqual(settings.load(sub, self.home)["models"]["lookup"], ("sonnet", "project"))

    def test_model_for(self):
        self.assertEqual(settings.model_for("escalation", self.project, self.home), "opus")
        with self.assertRaises(settings.SettingsError):
            settings.model_for("nope", self.project, self.home)


class BadInput(Base):
    def fails(self, content, text):
        self.write("user", content)
        with self.assertRaises(settings.SettingsError) as cm:
            settings.load(self.project, self.home)
        self.assertIn(text, str(cm.exception))
        self.assertIn(settings.FILE_NAME, str(cm.exception))

    def test_invalid_json(self):
        self.fails("{not json", "JSON")

    def test_top_level_not_an_object(self):
        self.fails("[]", "JSON object")

    def test_unknown_top_level_key(self):
        self.fails({"model": {}}, "unknown key")

    def test_unknown_role(self):
        self.fails({"models": {"two words": "sonnet"}}, "role name")
        self.fails({"models": {"": "sonnet"}}, "role name")

    def test_value_not_a_string(self):
        self.fails({"models": {"worker": 5}}, "non-empty string")
        self.fails({"models": {"worker": ""}}, "non-empty string")

    def test_bad_handoff(self):
        self.fails({"handoff": {"roles": ["builder"]}}, "unknown role")
        self.fails({"handoff": {"roles": "worker"}}, "list of role names")
        self.fails({"handoff": {"skill": 3}}, "handoff.skill")
        self.fails({"handoff": {"other": 1}}, "unknown key")

    def test_model_value_is_checked(self):
        self.fails({"models": {"worker": "gpt-4"}}, "'worker'")
        self.fails({"models": {"worker": "  "}}, "non-empty string")
        self.fails({"models": {"worker": "gpt-4"}}, "'gpt-4'")

    def test_model_value_is_stripped_and_aliases_pass(self):
        self.write("user", {"models": {"worker": " claude-sonnet-1 ", "fix": "fable", "review": "opus"}})
        self.assertEqual(self.model("worker")[0], "claude-sonnet-1")
        self.assertEqual(self.model("fix")[0], "fable")

    def test_handoff_roles_need_a_skill(self):
        self.fails({"handoff": {"roles": ["worker"]}}, "handoff.skill")
        self.write("user", {"handoff": {"skill": "athena", "roles": ["worker"]}})
        self.assertEqual(settings.load(self.project, self.home)["handoff"]["roles"][0], ["worker"])

    def test_project_file_errors_too(self):
        self.write("project", "{")
        with self.assertRaises(settings.SettingsError):
            settings.load(self.project, self.home)


HANDOFF_FILE = {
    "models": {"lookup": "athena", "worker": "athena", "review": "sonnet", "prReview": "opus", "fix": "athena",
               "escalation": "opus", "oneWayDoor": "opus", "fallback": "sonnet"},
    "handoff": {"name": "athena", "skill": "athena-handoff"},
}


class HandoffName(Base):
    def test_valid_file_and_fallbacks(self):
        self.write("user", HANDOFF_FILE)
        merged = settings.load(self.project, self.home)
        self.assertEqual(settings.resolve("worker", merged), ("athena-handoff", "sonnet"))
        self.assertEqual(settings.resolve("lookup", merged), ("athena-handoff", "sonnet"))
        self.assertEqual(settings.resolve("fix", merged), ("athena-handoff", "sonnet"))
        self.assertEqual(settings.resolve("review", merged), (None, "sonnet"))
        self.assertEqual(settings.resolve("prReview", merged), (None, "opus"))
        self.assertEqual(settings.model_for("worker", self.project, self.home), "sonnet")

    def test_unused_name_still_needs_skill(self):
        self.write("user", {"handoff": {"name": "athena"}})
        with self.assertRaises(settings.SettingsError) as cm:
            settings.load(self.project, self.home)
        self.assertIn("handoff.skill", str(cm.exception))

    def test_roles_list_falls_back_to_its_own_model(self):
        self.write("user", {"handoff": {"skill": "athena-handoff", "roles": ["worker"]}})
        merged = settings.load(self.project, self.home)
        self.assertEqual(settings.resolve("worker", merged), ("athena-handoff", "sonnet"))
        self.assertEqual(settings.resolve("fix", merged), (None, "sonnet"))

    def test_name_without_skill_fails(self):
        data = json.loads(json.dumps(HANDOFF_FILE))
        del data["handoff"]["skill"]
        self.write("user", data)
        with self.assertRaises(settings.SettingsError) as cm:
            settings.load(self.project, self.home)
        self.assertIn("handoff.skill", str(cm.exception))

    def test_name_cannot_be_a_claude_model(self):
        for bad in ("sonnet", "claude-x", ""):
            self.write("user", {"handoff": {"name": bad, "skill": "s"}})
            with self.assertRaises(settings.SettingsError):
                settings.load(self.project, self.home)

    def test_fallback_roles_must_be_claude(self):
        for role in ("escalation", "oneWayDoor", "prReview", "fallback", "orchestrator", "advisor"):
            data = json.loads(json.dumps(HANDOFF_FILE))
            data["models"][role] = "athena"
            self.write("user", data)
            with self.assertRaises(settings.SettingsError) as cm:
                settings.load(self.project, self.home)
            self.assertIn("Claude model", str(cm.exception))

    def test_other_non_claude_value_still_fails(self):
        data = json.loads(json.dumps(HANDOFF_FILE))
        data["models"]["fix"] = "gpt"
        self.write("user", data)
        with self.assertRaises(settings.SettingsError) as cm:
            settings.load(self.project, self.home)
        self.assertIn("not valid", str(cm.exception))

    def test_name_and_models_may_come_from_different_files(self):
        self.write("user", {"handoff": {"name": "athena", "skill": "athena-handoff"}})
        self.write("project", {"models": {"worker": "athena"}})
        self.assertEqual(self.model("worker"), ("athena", "project"))

    def test_cli_prints_handoff(self):
        self.write("user", HANDOFF_FILE)
        out = Cli("run_cli").run_cli.__func__(self)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stdout, r"name\s+athena")
        self.assertRegex(out.stdout, r"worker\s+-> athena-handoff, fallback sonnet")
        self.assertRegex(out.stdout, r"fix\s+-> athena-handoff, fallback sonnet")
        self.assertRegex(out.stdout, r"prReview\s+opus")


ATHENA = {"name": "athena", "skill": "athena-handoff"}


class Roles(Base):
    def load(self, content):
        self.write("user", content)
        return settings.load(self.project, self.home)

    def fails(self, content, text):
        with self.assertRaises(settings.SettingsError) as cm:
            self.load(content)
        self.assertIn(text, str(cm.exception))

    def test_new_default_roles(self):
        self.assertEqual(self.model("orchestrator"), ("opus", "default"))
        self.assertEqual(self.model("advisor"), ("fable", "default"))

    def test_review_may_be_handed_off(self):
        merged = self.load({"models": {"review": "athena"}, "handoff": ATHENA})
        self.assertEqual(settings.resolve("review", merged), ("athena-handoff", "sonnet"))

    def test_claude_only_roles(self):
        for role in ("prReview", "escalation", "oneWayDoor", "fallback", "orchestrator", "advisor"):
            self.fails({"models": {role: "athena"}, "handoff": ATHENA}, "Claude model")
            self.fails({"handoff": {"skill": "athena-handoff", "roles": [role]}}, "cannot be handed off")

    def test_custom_role(self):
        self.assertEqual(settings.resolve("docs", self.load({"models": {"docs": "haiku"}})), (None, "haiku"))
        merged = self.load({"models": {"Docs_2-b": "athena"}, "handoff": ATHENA})
        self.assertEqual(settings.resolve("Docs_2-b", merged), ("athena-handoff", "sonnet"))
        self.assertEqual(settings.model_for("Docs_2-b", self.project, self.home), "sonnet")

    def test_custom_role_in_handoff_roles_may_be_defined_in_another_file(self):
        self.write("project", {"models": {"docs": "haiku"}})
        merged = self.load({"handoff": {"skill": "athena-handoff", "roles": ["docs"]}})
        self.assertEqual(settings.resolve("docs", merged), ("athena-handoff", "haiku"))

    def test_role_name_that_differs_from_a_built_in_only_in_case(self):
        self.write("project", {"models": {"prreview": "opus"}})
        with self.assertRaises(settings.SettingsError) as cm:
            settings.load(self.project, self.home)
        self.assertIn(os.path.join("project", ".claude", settings.FILE_NAME), str(cm.exception))
        self.assertIn('write "prReview"', str(cm.exception))
        self.assertNotIn(os.path.join("home", ".claude"), str(cm.exception))

    def test_custom_role_names_that_differ_only_in_case(self):
        self.fails({"models": {"docs": "haiku", "Docs": "opus"}}, "differ only in case")
        self.write("project", {"models": {"DOCS": "opus"}})
        with self.assertRaises(settings.SettingsError) as cm:
            self.load({"models": {"docs": "haiku"}})
        for level in ("home", "project"):
            self.assertIn(os.path.join(level, ".claude", settings.FILE_NAME), str(cm.exception))

    def test_model_id_without_a_family(self):
        for value in ("claude-athena", "claude-x-1", "claude-opusx"):
            self.fails({"models": {"worker": value}}, "names no family")
        self.assertEqual(self.load({"models": {"worker": "claude-3-5-haiku-1"}})["models"]["worker"][0],
                         "claude-3-5-haiku-1")

    def test_resolve_unknown_role(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve("nope", self.load({}))

    def test_alias(self):
        for value, alias in (("opus", "opus"), ("claude-opus-5-6", "opus"), ("claude-3-5-haiku-1", "haiku"),
                             ("claude-fable-5-2[1m]", "fable"), ("claude-athena", "claude-athena")):
            self.assertEqual(settings.agent_alias(value), alias)

    def test_render_marks_custom_roles(self):
        out = settings.render(self.load({"models": {"docs": "athena", "worker": "opus"}, "handoff": ATHENA}))
        self.assertRegex(out, r"docs\s+athena\s+user \(custom role\)")
        self.assertRegex(out, r"worker\s+opus\s+user\n")
        self.assertRegex(out, r"docs\s+-> athena-handoff, fallback sonnet")
        self.assertRegex(out, r"advisor\s+fable\s+default")


class Cli(Base):
    def run_cli(self):
        env = dict(os.environ, HOME=self.home)
        return subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.py"),
                               "--project", self.project], capture_output=True, text=True, env=env)

    def test_prints_sources(self):
        self.write("project", {"models": {"worker": "opus"}})
        out = self.run_cli()
        self.assertEqual(out.returncode, 0)
        self.assertRegex(out.stdout, r"worker\s+opus\s+project")
        self.assertRegex(out.stdout, r"lookup\s+haiku\s+default")

    def test_bad_file_exits_2_with_a_message(self):
        self.write("user", "{")
        out = self.run_cli()
        self.assertEqual(out.returncode, 2)
        self.assertIn("orchestrator settings error", out.stderr)


if __name__ == "__main__":
    unittest.main()
