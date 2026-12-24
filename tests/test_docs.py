"""The README and the example configuration are checked against the real parser, API and policy."""
import argparse
import ast
import contextlib
import inspect
import io
import re
import shlex
import tomllib
import unittest
from dataclasses import fields
from pathlib import Path

from orchestrator.__main__ import _parser
from orchestrator.controller import Orchestrator
from orchestrator.policy import GATE_CATEGORIES, Config

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
EXAMPLE = (ROOT / "examples/config.toml").read_text(encoding="utf-8")


def blocks(language):
    return re.findall(rf"^```{language}\n(.*?)^```", README, re.S | re.M)


def documented():
    for block in blocks("bash"):
        for line in block.replace("\\\n", " ").splitlines():
            for text in re.findall(r"python3 -m orchestrator ([^']*)", line.split(" # ")[0]):
                if not line.startswith("#"):
                    yield shlex.split(text)


class Readme(unittest.TestCase):
    def commands(self):
        action = next(a for a in _parser()._actions if isinstance(a, argparse._SubParsersAction))
        return action.choices

    def test_every_documented_command_parses(self):
        seen = set()
        for argv in documented():
            with self.subTest(" ".join(argv)):
                if argv == ["--help"]:
                    continue
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    try:
                        seen.add(_parser().parse_args(argv).command)
                    except SystemExit:
                        self.fail(err.getvalue())
        self.assertEqual(seen, set(self.commands()))  # and nothing is left undocumented

    def test_every_mentioned_option_exists(self):
        options = {o for p in self.commands().values() for a in p._actions for o in a.option_strings}
        options |= {o for a in _parser()._actions for o in a.option_strings}
        foreign = {"--text", "--max-turns", "--oneline", "--what", "--resume", "--immutable"}  # other programs
        self.assertEqual(set(re.findall(r"(?<![\w-])--[a-z][a-z-]+", README)) - options - foreign, set())
        for name in ("run", "resume"):
            for option in (o for a in self.commands()[name]._actions for o in a.option_strings if o.startswith("--")):
                if option not in ("--help", "--run"):
                    self.assertIn(f"`{option}", README)

    def test_python_example_matches_the_api(self):
        (code,) = blocks("python")
        calls = [n for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and getattr(n.func.value, "id", "") == "orch"]
        self.assertGreater(len(calls), 8)
        for call in calls:
            with self.subTest(call.func.attr):
                inspect.signature(getattr(Orchestrator, call.func.attr)).bind(
                    None, *call.args, **{k.arg: k.value for k in call.keywords})

    def test_linked_files_exist(self):
        for target in re.findall(r"\]\(([^)#]+)\)", README):
            self.assertTrue((ROOT / target).exists(), target)


class Example(unittest.TestCase):
    def test_example_shows_the_defaults(self):
        config, defaults = Config.from_dict(tomllib.loads(EXAMPLE)), Config()
        for f in fields(Config):
            with self.subTest(f.name):
                if f.name in ("verification", "gate"):
                    self.assertTrue(getattr(config, f.name))
                else:
                    self.assertEqual(getattr(config, f.name), getattr(defaults, f.name))
                    if f.name not in ("setup", "profile", "service"):
                        self.assertRegex(EXAMPLE, rf"(?m)^(# )?{f.name} = ")

    def test_commented_examples_are_valid(self):
        config = Config.from_dict(tomllib.loads(re.sub(r"(?m)^#: ?", "", EXAMPLE)))
        self.assertEqual([len(config.setup), len(config.verification), len(config.profile), len(config.gate)], [1, 6, 2, 3])
        for category in GATE_CATEGORIES:
            self.assertIn(category, EXAMPLE)


if __name__ == "__main__":
    unittest.main()
