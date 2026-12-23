"""Bundled files, and the directory that keys and other state are kept in."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import override
import unittest
from unittest.mock import patch

from foundry_local_proxy import paths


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
