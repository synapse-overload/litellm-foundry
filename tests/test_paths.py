"""Bundled files, and the directory that keys and other state are kept in."""

import argparse
import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory, gettempdir
from typing import override
import unittest
from unittest.mock import patch

from foundry_local_proxy import foundry, paths, proxy


class BundledFileTests(unittest.TestCase):
    def test_files_ship_inside_the_package(self):
        package = Path(paths.__file__).resolve().parent

        for path in (paths.BICEP, paths.MODELS, paths.POLICY):
            with self.subTest(path.name):
                self.assertTrue(path.is_file())
                self.assertTrue(path.is_relative_to(package))

    def test_bicep_finds_the_models_in_its_own_directory(self):
        self.assertEqual(paths.BICEP.parent, paths.MODELS.parent)
        self.assertIn(
            f"loadJsonContent('{paths.MODELS.name}')",
            paths.BICEP.read_text(encoding="utf-8"),
        )
        self.assertTrue(json.loads(paths.MODELS.read_text(encoding="utf-8")))


class InstalledCopyTests(unittest.TestCase):
    def test_no_message_tells_the_user_to_run_uv(self):
        """An installed copy has its commands on PATH, but no uv project."""
        package = Path(paths.__file__).resolve().parent

        for module in sorted(package.glob("*.py")):
            with self.subTest(module.name):
                self.assertNotIn("uv run", module.read_text(encoding="utf-8"))


class StateRootTests(unittest.TestCase):
    @override
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()

    def state(self, *, windows=False, **environment):
        return paths.user_state_directory(environment, self.home, windows=windows)

    def test_checkout_keeps_its_state_in_its_own_directories(self):
        checkout = Path(__file__).resolve().parents[1]

        self.assertEqual(paths.state_root(checkout), checkout)

    def test_installed_copy_never_writes_next_to_its_code(self):
        packages = self.root / "site-packages"
        packages.mkdir()
        environment = {
            "XDG_STATE_HOME": str(self.root / "state"),
            "LOCALAPPDATA": str(self.root / "state"),
        }

        with patch.dict(os.environ, environment):
            expected = self.root / "state" / "foundry-local-proxy"
            self.assertEqual(paths.state_root(packages), expected)

            # Another project's file must not make site-packages a checkout.
            stray = packages / "pyproject.toml"
            stray.write_text('[project]\nname = "another"\n', encoding="utf-8")
            self.assertEqual(paths.state_root(packages), expected)

    def test_defaults_follow_the_platform(self):
        self.assertEqual(
            self.state(), self.home / ".local" / "state" / "foundry-local-proxy"
        )
        self.assertEqual(
            self.state(windows=True),
            self.home / "AppData" / "Local" / "foundry-local-proxy",
        )

    def test_environment_overrides_need_an_absolute_path(self):
        chosen = self.root / "chosen"

        self.assertEqual(
            self.state(XDG_STATE_HOME=str(chosen)), chosen / "foundry-local-proxy"
        )
        self.assertEqual(
            self.state(windows=True, LOCALAPPDATA=str(chosen)),
            chosen / "foundry-local-proxy",
        )
        self.assertEqual(self.state(XDG_STATE_HOME="relative"), self.state())

    @unittest.skipIf(os.name == "nt", "creating links needs a privilege on Windows")
    def test_linked_state_directory_is_resolved(self):
        # Private files refuse links, so an unresolved path could never be used.
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real, target_is_directory=True)

        self.assertEqual(
            self.state(XDG_STATE_HOME=str(link)), real / "foundry-local-proxy"
        )


class SettingsTests(unittest.TestCase):
    """The flags win over the variables, and the variables over the defaults."""

    @override
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(paths.STATE_VARIABLE, None)
        os.environ.pop(paths.RUNTIME_VARIABLE, None)

    def test_state_variable_replaces_the_default(self):
        default = paths.state_root()
        os.environ[paths.STATE_VARIABLE] = str(self.root)

        self.assertNotEqual(default, self.root)
        self.assertEqual(paths.state_root(), self.root)
        self.assertEqual(paths.secrets(), self.root / ".secrets")
        self.assertEqual(paths.telemetry(), self.root / ".local" / "telemetry")

    def test_state_variable_needs_no_home_directory(self):
        # A container may run as a user ID that has no home at all.
        os.environ[paths.STATE_VARIABLE] = str(self.root)

        with patch.object(Path, "home", side_effect=RuntimeError("no home")):
            self.assertEqual(paths.state_root(self.root), self.root)

    def test_empty_variable_counts_as_unset(self):
        default = paths.state_root()
        os.environ[paths.STATE_VARIABLE] = ""

        self.assertEqual(paths.state_root(), default)

    @unittest.skipIf(os.name == "nt", "creating links needs a privilege on Windows")
    def test_configured_link_is_resolved(self):
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real, target_is_directory=True)
        os.environ[paths.STATE_VARIABLE] = str(link)

        self.assertEqual(paths.state_root(), real)

    def test_flags_override_the_variables_for_child_processes_too(self):
        os.environ[paths.STATE_VARIABLE] = str(self.root / "variable")
        chosen = self.root / "flag"

        paths.apply_arguments(argparse.Namespace(state_dir=chosen))

        self.assertEqual(paths.state_root(), chosen)
        self.assertEqual(os.environ[paths.STATE_VARIABLE], str(chosen))

    def test_every_command_accepts_a_state_directory(self):
        for parser in (foundry.parser(), proxy._parser()):
            for action in parser._actions:
                if not isinstance(action, argparse._SubParsersAction):
                    continue
                for name, command in action.choices.items():
                    with self.subTest(program=parser.prog, command=name):
                        flags = command._option_string_actions
                        self.assertIn("--state-dir", flags)

    def test_unusable_directories_are_usage_errors(self):
        for program, command in ((foundry.main, "target"), (proxy.main, "check")):
            for variable in (paths.STATE_VARIABLE, paths.RUNTIME_VARIABLE):
                with (
                    self.subTest(command=command, variable=variable),
                    patch.dict(os.environ, {variable: "relative"}),
                ):
                    message = self.usage_error(program, [command])
                    self.assertIn(f"{variable} must be an absolute path", message)

            with self.subTest(command=command, flag="empty"):
                message = self.usage_error(program, [command, "--state-dir", ""])
                self.assertIn("must not be empty", message)

    def usage_error(self, program, argv):
        with (
            contextlib.redirect_stderr(StringIO()) as output,
            self.assertRaises(SystemExit) as stopped,
        ):
            program(argv)

        self.assertEqual(stopped.exception.code, 2)
        return output.getvalue()

    def test_runtime_directory_is_private_and_removed(self):
        parent = self.root / "run" / "proxy"
        os.environ[paths.RUNTIME_VARIABLE] = str(parent)

        with paths.runtime_directory("test-") as name:
            directory = Path(name)
            self.assertEqual(directory.parent, parent)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

        self.assertFalse(directory.exists())
        self.assertTrue(parent.is_dir())

    def test_runtime_files_default_to_the_system_temporary_directory(self):
        with paths.runtime_directory("test-") as name:
            self.assertEqual(Path(name).parent, Path(gettempdir()))
