"""The system-wide installation: its unit, its permissions and its command."""

import configparser
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import override
import unittest
from unittest import mock

from foundry_local_proxy import (
    cli,
    foundry,
    foundry_deployments,
    foundry_setup,
    paths,
    private_files,
    proxy,
    settings,
    system_state,
)

PACKAGING = Path(__file__).resolve().parents[1] / "packaging" / "systemd"
ENDPOINT = "https://my-foundry.openai.azure.com/openai/v1"


class SystemStateTestCase(unittest.TestCase):
    """The system-wide state, kept in a temporary directory."""

    @override
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(temporary).resolve() / "state"
        self.enterContext(mock.patch.object(system_state, "STATE", self.state))
        self.enterContext(
            mock.patch.object(paths, "state_root", return_value=self.state)
        )


@unittest.skipIf(sys.platform == "win32", "POSIX permissions")
class SharingTests(SystemStateTestCase):
    def write_as_root(self, *names):
        """Write files as root would, recording who gets each one."""
        groups = {
            system_state.SERVICE_GROUP: SimpleNamespace(gr_gid=71),
            system_state.CLIENT_GROUP: SimpleNamespace(gr_gid=72),
        }
        owners = {}

        for name in names:
            with (
                mock.patch.object(os, "geteuid", return_value=0),
                mock.patch.object(os, "chown") as chown,
                mock.patch("grp.getgrnam", side_effect=groups.__getitem__),
            ):
                private_files.atomic_write(self.state / name, "content")
            mode = stat.S_IMODE((self.state / name).stat().st_mode)
            group = chown.call_args.args[1:] if chown.called else None
            owners[name] = (mode, group)
        return owners

    def test_each_file_is_readable_only_by_those_who_need_it(self):
        snapshot = ".local/foundry-deployments/account.json"
        service, clients, nobody = (0o640, (0, 71)), (0o640, (0, 72)), (0o600, None)

        expected = {
            ".secrets/foundry.json": service,
            ".secrets/proxy.key": clients,
            ".local/settings.json": clients,
            snapshot: clients,
            ".secrets/azure-login.json": nobody,
            ".secrets/foundry.lock": nobody,
            ".local/anything-else.json": nobody,
        }
        self.assertEqual(self.write_as_root(*expected), expected)

    def test_a_private_setup_shares_nothing(self):
        with mock.patch.object(os, "chown") as chown:
            private_files.atomic_write(self.state / ".secrets" / "proxy.key", "x")
            with mock.patch.object(os, "geteuid", return_value=0):
                private_files.atomic_write(self.state.parent / "proxy.key", "x")

        chown.assert_not_called()


class UserTests(SystemStateTestCase):
    """A member of the client group, who may not read the Azure key."""

    def test_the_catalog_comes_from_the_shared_settings(self):
        settings.save(endpoint=ENDPOINT)
        refused = PermissionError("no")

        with (
            mock.patch.object(proxy, "azure_credentials", side_effect=refused),
            mock.patch.object(proxy, "effective_config") as effective,
        ):
            effective.return_value = ({"model_list": []}, [])
            self.assertEqual(proxy.catalog(), {})

        self.assertEqual(effective.call_args.args[2], ENDPOINT)

    def test_an_endpoint_that_was_never_saved_is_reported(self):
        with self.assertRaisesRegex(ValueError, "foundry-local-proxy setup"):
            settings.saved_endpoint()

    def test_a_refusal_says_which_access_is_missing(self):
        refused = PermissionError("no")

        with mock.patch.object(proxy, "check", side_effect=refused):
            self.assertIn("usermod -aG foundry-proxy-users", self.errors("check"))
        with mock.patch.object(settings, "saved_port", side_effect=refused):
            self.assertIn("usermod -aG foundry-proxy-users", self.errors("check"))
        with mock.patch.object(proxy, "start", side_effect=refused):
            self.assertIn("sudo systemctl start", self.errors("start"))

    @unittest.skipIf(sys.platform == "win32", "POSIX accounts")
    def test_setup_needs_root_before_it_asks_anything(self):
        with mock.patch.object(os, "geteuid", return_value=1000):
            self.assertIn("run it with sudo", self.errors("setup"))

    def errors(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            try:
                failed = cli.main(list(argv)) != 0
            except SystemExit as stop:
                failed = bool(stop.code)
        self.assertTrue(failed)
        return output.getvalue()


class ServiceTests(SystemStateTestCase):
    @override
    def setUp(self):
        super().setUp()
        self.systemd = self.state.parent / "systemd"
        self.enterContext(
            mock.patch.object(system_state, "SYSTEMD_RUNNING", self.systemd)
        )
        self.systemctl = self.enterContext(
            mock.patch.object(
                subprocess, "run", return_value=SimpleNamespace(returncode=0)
            )
        )

    def report(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            foundry_setup._report(4000)
        return output.getvalue()

    def test_setup_enables_and_restarts_the_service(self):
        self.systemd.mkdir()

        output = self.report()

        actions = [call.args[0][1] for call in self.systemctl.call_args_list]
        self.assertEqual(actions, ["enable", "restart"])
        self.assertIn("The proxy listens on", output)
        self.assertIn("foundry-proxy-users", output)

    def test_a_container_without_systemd_starts_it_in_the_foreground(self):
        output = self.report()

        self.systemctl.assert_not_called()
        self.assertIn("foundry-local-proxy start", output)

    def test_a_private_setup_leaves_the_service_alone(self):
        self.systemd.mkdir()

        with mock.patch.object(paths, "state_root", return_value=self.state.parent):
            self.assertFalse(system_state.restart_service())

        self.systemctl.assert_not_called()

    def test_a_service_that_does_not_start_is_an_error(self):
        self.systemd.mkdir()
        self.systemctl.return_value = SimpleNamespace(returncode=1)

        with self.assertRaisesRegex(OSError, "journalctl -u foundry-local-proxy"):
            system_state.restart_service()


if sys.platform != "win32":

    class ReadinessTests(unittest.TestCase):
        @override
        def setUp(self):
            directory = self.enterContext(tempfile.TemporaryDirectory())
            self.address = str(Path(directory) / "notify")
            self.systemd = self.enterContext(
                contextlib.closing(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            )
            self.systemd.bind(self.address)
            self.systemd.settimeout(5)
            self.enterContext(
                mock.patch.dict(os.environ, {"NOTIFY_SOCKET": self.address})
            )

        def test_ready_is_reported_once_the_port_accepts_connections(self):
            running = mock.Mock(poll=mock.Mock(return_value=None))
            attempts = [ConnectionRefusedError(), mock.MagicMock()]

            with (
                mock.patch.object(socket, "create_connection", side_effect=attempts),
                mock.patch.object(proxy.time, "sleep") as sleep,
            ):
                proxy._report_readiness(running, 4000)

            sleep.assert_called_once()
            self.assertEqual(self.systemd.recv(64), b"READY=1")

        def test_a_proxy_that_ends_first_is_never_ready(self):
            ended = mock.Mock(poll=mock.Mock(return_value=1))

            proxy._report_readiness(ended, 4000)

            self.systemd.setblocking(False)
            with self.assertRaises(BlockingIOError):
                self.systemd.recv(64)

        def test_the_server_process_cannot_report(self):
            environment = dict(os.environ)
            proxy._set_proxy_runtime(environment, "sk-test")
            self.assertNotIn("NOTIFY_SOCKET", environment)


class CommandTests(unittest.TestCase):
    def run_cli(self, *argv):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = cli.main(list(argv))
        return status, output.getvalue(), errors.getvalue()

    def test_one_command_offers_every_subcommand(self):
        status, output, _ = self.run_cli("--help")

        self.assertEqual(status, 0)
        account, local = foundry.command_help("x"), proxy.command_help("x")
        self.assertFalse(account.keys() & local.keys())
        for name in account | local:
            self.assertRegex(output, rf"(?m)^  {name} +\w")

    def test_a_missing_or_unknown_command_shows_the_list(self):
        for argv in ((), ("bogus",)):
            status, output, errors = self.run_cli(*argv)

            self.assertEqual((status, output), (2, ""))
            self.assertIn("setup", errors)

    def test_each_command_reaches_its_own_parser(self):
        with mock.patch.object(foundry, "main", return_value=3) as account:
            self.assertEqual(cli.main(["login", "--tenant", "x"]), 3)
        account.assert_called_once_with(["login", "--tenant", "x"], program=cli.PROGRAM)

        with mock.patch.object(proxy, "main", return_value=4) as local:
            self.assertEqual(cli.main(["start"]), 4)
        local.assert_called_once_with(["start"], program=cli.PROGRAM)


class PackagedFileTests(unittest.TestCase):
    """The packaged files repeat names that the code uses."""

    def text(self, suffix):
        path = PACKAGING / f"foundry-local-proxy.{suffix}"
        return path.read_text(encoding="utf-8")

    def test_the_unit_agrees_with_the_code(self):
        unit = configparser.RawConfigParser(strict=False)
        unit.optionxform = str  # type: ignore[assignment, method-assign]
        unit.read_string(self.text("service"))
        service = unit["Service"]

        self.assertEqual(system_state.SERVICE, "foundry-local-proxy.service")
        self.assertEqual(service["User"], system_state.SERVICE_GROUP)
        self.assertEqual(service["SupplementaryGroups"], system_state.CLIENT_GROUP)
        self.assertEqual(service["ExecStart"], f"/usr/bin/{cli.PROGRAM} start")
        self.assertIn(
            f"{paths.STATE_VARIABLE}={system_state.STATE.as_posix()}\n",
            self.text("service"),
        )
        self.assertEqual(
            unit["Unit"]["ConditionPathExists"],
            f"{system_state.STATE.as_posix()}/.secrets/foundry.json",
        )

    def test_the_directories_belong_to_root_except_telemetry(self):
        rows = re.findall(r"(?m)^d (\S+) +(\d+) (\S+) +(\S+)$", self.text("tmpfiles"))
        writable = [path for path, _, owner, _ in rows if owner != "root"]

        self.assertEqual(len(rows), 5)
        self.assertEqual(
            writable, [f"{system_state.STATE.as_posix()}/.local/telemetry"]
        )

        accounts = self.text("sysusers")
        self.assertIn(f"\nu {system_state.SERVICE_GROUP} ", accounts)
        self.assertIn(f"\ng {system_state.CLIENT_GROUP} ", accounts)

    def test_the_packages_agree_with_the_code(self):
        build = (PACKAGING.parent / "build.py").read_text(encoding="utf-8")
        project = (PACKAGING.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        install = (PACKAGING.parent / "test-install.sh").read_text(encoding="utf-8")

        (python,) = re.findall(r'(?m)^PYTHON = "(.+)"$', build)
        self.assertIn(f'requires-python = ">={python},', project)
        self.assertIn('exclude-dependencies = ["litellm-enterprise"', project)
        self.assertIn(f'{{"schema": {foundry_deployments.SNAPSHOT_SCHEMA},', install)

    def test_a_release_of_the_proxy_alone_keeps_the_runtime(self):
        path = PACKAGING.parent / "build.py"
        spec = importlib.util.spec_from_file_location("packaging_build", path)
        assert spec is not None and spec.loader is not None
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)

        def lock(proxy: str, httpx: str) -> str:
            versions = {build.NAME: proxy, "httpx": httpx}
            return "".join(
                f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
                for name, version in versions.items()
            )

        answers = {
            "release:uv.lock": lock("0.2.0", "2"),
            "release^:uv.lock": lock("0.1.0", "2"),
            "update:uv.lock": lock("0.1.0", "2"),
            "update^:uv.lock": lock("0.1.0", "1"),
        }

        def run(*command: str, environment: object = None) -> str:
            if command[1] == "log":
                return "release 202602010000\nupdate 202601010000"
            return answers.get(command[2], "the same build script")

        with mock.patch.object(build, "run", run):
            self.assertRegex(build.runtime_version(), r"^[\d.]+\.202601010000$")

    def test_the_command_uses_the_shared_state(self):
        script = (PACKAGING.parent / "foundry-local-proxy.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            f"{{{paths.STATE_VARIABLE}:={system_state.STATE.as_posix()}}}", script
        )


if __name__ == "__main__":
    unittest.main()
