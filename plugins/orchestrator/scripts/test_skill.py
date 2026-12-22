"""Checks on the instructions: short, no dead names, no text about a flow that is gone."""

import json
import os
import re
import unittest

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS = os.path.join(PLUGIN, "skills")
ORCHESTRATOR = os.path.join(SKILLS, "orchestrator")
MAX_LINES = 200
GONE = ("Ask me to close", "stop_watch", "Run on Opus")


def read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


def instruction_files():
    """Every skill and reference file of the plugin."""
    return [os.path.join(folder, name) for folder, _, names in os.walk(SKILLS)
            for name in sorted(names) if name.endswith(".md")]


class Skill(unittest.TestCase):
    def test_is_short(self):
        self.assertLessEqual(len(read(ORCHESTRATOR, "SKILL.md").splitlines()), MAX_LINES)

    def assert_named_files_exist(self, pattern, folders):
        there = {name for folder in folders for name in os.listdir(folder)}
        found = {path: set(re.findall(pattern, read(path))) for path in instruction_files()}
        self.assertTrue(found[os.path.join(ORCHESTRATOR, "SKILL.md")])
        for path, names in found.items():
            with self.subTest(file=os.path.relpath(path, PLUGIN)):
                self.assertEqual(names - there, set())

    def test_scripts_they_name_exist(self):
        self.assert_named_files_exist(r"[\w-]+\.(?:py|sh)\b", [os.path.join(PLUGIN, "scripts"), os.path.join(PLUGIN, "hooks")])

    def test_references_they_name_exist(self):
        self.assert_named_files_exist(r"references/([\w-]+\.md)\b", [os.path.join(ORCHESTRATOR, "references")])

    def test_nothing_describes_a_flow_that_is_gone(self):
        files = instruction_files()
        self.assertTrue(files)
        for path in files:
            text = " ".join(read(path).split())  # a phrase can stand on two lines
            for phrase in GONE:
                with self.subTest(file=os.path.relpath(path, PLUGIN), phrase=phrase):
                    self.assertNotIn(phrase, text)


class Hooks(unittest.TestCase):
    def test_every_command_names_a_file_that_exists(self):
        events = json.loads(read(PLUGIN, "hooks", "hooks.json"))["hooks"]
        commands = [hook["command"] for groups in events.values() for group in groups for hook in group["hooks"]]
        self.assertTrue(commands)
        for command in commands:
            files = re.findall(r"\$\{CLAUDE_PLUGIN_ROOT\}/([\w./-]+)", command)
            with self.subTest(command=command):
                self.assertTrue(files)
                self.assertEqual([f for f in files if not os.path.isfile(os.path.join(PLUGIN, f))], [])


if __name__ == "__main__":
    unittest.main()
