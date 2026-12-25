"""The setup command: flags, terminal screens, and what both of them configure."""

import contextlib
from datetime import UTC, datetime
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
from typing import Any, override
import unittest
from unittest import mock

from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from foundry_local_proxy import (
    foundry,
    foundry_account,
    foundry_azure,
    foundry_deployments,
    foundry_firewall,
    foundry_login,
    foundry_setup,
    paths,
    proxy,
    settings,
)

SUB = "12345678-1234-1234-1234-123456789abc"
OTHER_SUB = "01234567-1234-1234-1234-123456789abc"
KEYS = {"key1": "test-secret-one", "key2": "test-secret-two"}
ENDPOINT = "https://my-foundry.openai.azure.com/openai/v1"
MY_IP = "8.8.8.8"

ACCOUNT = ("--subscription", SUB, "--resource-group", "rg", "--name", "my-foundry")

ENTER, TAB, DOWN, CANCEL = "\r", "\t", "\x1b[B", "\x1b[C\r"
# Select the marked entry of a list, then press the button.
PICK = ENTER + TAB + ENTER
# Leave the text field, then press the button.
ACCEPT = ENTER + ENTER


def free_port():
    with socket.socket() as server:
        server.bind((proxy.HOST, 0))
        return server.getsockname()[1]


class FakeAzure:
    """Two subscriptions; the first holds two accounts and another resource."""

    def __init__(self):
        self.subscriptions = [("Dev", SUB), ("Production", OTHER_SUB)]
        self.accounts = [("my-foundry", "AIServices"), ("other", "OpenAI")]
        self.rules = [{"value": "9.9.9.9"}]
        self.signed_in = True
        self.sent: list[tuple[str, str]] = []

    def __call__(self, method, path, api_version, *, body=None, **_):
        self.sent.append((method, path))
        if not self.signed_in:
            raise foundry_login.SignInRequired

        if path == "/subscriptions":
            return self.page(
                {"subscriptionId": value, "displayName": name, "state": "Enabled"}
                for name, value in self.subscriptions
            )

        match method, path.rpartition("/")[2]:
            case "GET", "accounts":
                entries = [*self.accounts, ("speech", "SpeechServices")]
                return self.page(
                    {"id": self.account_id(name), "name": name, "kind": kind}
                    for name, kind in entries
                )
            case "GET", "deployments":
                model = {"name": "test-model", "format": "OpenAI"}
                properties = {
                    "provisioningState": "Succeeded",
                    "model": model,
                    "capabilities": {"responses": "true"},
                }
                return self.page([{"name": "astra", "properties": properties}])
            case "POST", "listKeys":
                return KEYS
            case "GET", name:
                return self.account(name)
            case "PATCH", _:
                self.rules = body["properties"]["networkAcls"]["ipRules"]
                return None
        raise AssertionError((method, path))

    @staticmethod
    def page(rows):
        return {"value": list(rows)}

    @staticmethod
    def account_id(name):
        return (
            f"/subscriptions/{SUB}/resourceGroups/rg/providers/"
            f"Microsoft.CognitiveServices/accounts/{name}"
        )

    def account(self, name):
        acl = {"defaultAction": "Deny", "ipRules": list(self.rules)}
        return {
            "id": self.account_id(name),
            "properties": {
                "customSubDomainName": name,
                "networkAcls": acl,
                "provisioningState": "Succeeded",
            },
        }

    @property
    def writes(self):
        return [path for method, path in self.sent if method in ("PATCH", "PUT")]


class SetupTestCase(unittest.TestCase):
    @override
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.enterContext(
            mock.patch.object(paths, "state_root", return_value=self.state)
        )
        self.azure = FakeAzure()
        self.enterContext(
            mock.patch.object(foundry_azure, "request", side_effect=self.azure)
        )
        self.enterContext(
            mock.patch.object(
                foundry_azure, "egress_ip", side_effect=lambda value=None: MY_IP
            )
        )
        self.port = free_port()

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = foundry.main(["setup", *args])
        for key in KEYS.values():
            self.assertNotIn(key, output.getvalue())
        return status, output.getvalue()

    def credentials(self) -> dict[str, Any]:
        text = foundry_account.credentials_path().read_text(encoding="utf-8")
        data: dict[str, Any] = json.loads(text)
        return data

    def assert_configured(self, name="my-foundry"):
        saved = self.credentials()
        self.assertEqual(saved["target"]["name"], name)
        self.assertEqual(saved["api_key"], KEYS["key1"])
        self.assertEqual(settings.saved_port(), self.port)
        self.assertTrue(proxy.proxy_key(proxy.default_key_path()).startswith("sk-"))

        # Everything the proxy needs in order to start is there.
        config, _ = proxy.prepare_proxy(None)
        self.assertEqual([r["model_name"] for r in config["model_list"]], ["astra"])

    def assert_nothing_saved(self):
        self.assertFalse(foundry_account.credentials_path().exists())
        self.assertFalse(settings.settings_path().exists())
        self.assertFalse(proxy.default_key_path().exists())
        self.assertEqual(self.azure.writes, [])


class FlagTests(SetupTestCase):
    def flags(self, firewall="keep"):
        port = str(self.port)
        return "--non-interactive", *ACCOUNT, "--port", port, "--firewall", firewall

    def test_flags_configure_everything_and_can_be_repeated(self):
        for _ in range(2):
            status, output = self.cli(*self.flags())

            self.assertEqual(status, 0, output)
            self.assert_configured()
            self.assertIn(f"127.0.0.1:{self.port}/v1", output)
            self.assertIn(str(self.state), output)
            self.assertIn(".secrets/proxy.key", output)
            self.assertTrue((self.state / ".secrets/proxy.key").is_file())
            self.assertEqual(self.azure.writes, [])

    def test_every_missing_flag_is_named_at_once(self):
        status, output = self.cli("--non-interactive", "--name", "my-foundry")

        self.assertEqual(status, 1)
        self.assertIn("--subscription, --resource-group, --firewall, --port", output)
        self.assert_nothing_saved()

    def test_questions_need_a_terminal(self):
        status, output = self.cli()

        self.assertEqual(status, 1)
        self.assertIn("--non-interactive", output)
        self.assert_nothing_saved()

    def test_the_firewall_changes_only_on_request_and_keeps_other_rules(self):
        status, output = self.cli(*self.flags("update"))

        self.assertEqual(status, 0, output)
        self.assertEqual(self.azure.rules, [{"value": "9.9.9.9"}, {"value": MY_IP}])

    def test_an_earlier_address_can_be_replaced(self):
        status, output = self.cli(*self.flags("update"), "--old-ip", "9.9.9.9")

        self.assertEqual(status, 0, output)
        self.assertEqual(self.azure.rules, [{"value": MY_IP}])

        status, output = self.cli(*self.flags("keep"), "--old-ip", "9.9.9.9")
        self.assertEqual(status, 1)
        self.assertIn("--firewall update", output)

    def test_a_firewall_failure_keeps_the_rest_and_says_what_to_run(self):
        with mock.patch.object(
            foundry_firewall, "update", side_effect=foundry.FoundryError("refused")
        ):
            status, output = self.cli(*self.flags("update"))

        self.assertEqual(status, 1)
        self.assertIn("foundry-local-proxy firewall --keep-existing", output)
        self.assertIn("refused", output)
        self.assert_configured()

    def test_a_busy_or_invalid_port_stops_before_anything_is_saved(self):
        with socket.socket() as other:
            other.bind((proxy.HOST, self.port))
            other.listen()
            status, output = self.cli(*self.flags())

        self.assertEqual(status, 1)
        self.assertIn("not available", output)
        self.assert_nothing_saved()

        for port in ("0", "65536", "http"):
            with (
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                foundry.main(["setup", "--port", port])

    def test_the_port_of_the_running_proxy_can_be_kept(self):
        settings.save(port=self.port)

        with socket.socket() as running:
            running.bind((proxy.HOST, self.port))
            running.listen()
            status, output = self.cli(*self.flags())

        self.assertEqual(status, 0, output)

    def test_the_commands_use_the_saved_port(self):
        settings.save(port=self.port)

        with mock.patch.object(proxy, "start", return_value=0) as start:
            self.assertEqual(proxy.main([]), 0)
            self.assertEqual(start.call_args.args[0], self.port)
            self.assertEqual(proxy.main(["start", "--port", "4999"]), 0)
            self.assertEqual(start.call_args.args[0], 4999)

            for text in ("not json", "[]", '{"port": "4000"}', '{"port": 0}'):
                settings.settings_path().write_text(text, encoding="utf-8")
                errors = io.StringIO()
                with (
                    self.subTest(text=text),
                    contextlib.redirect_stderr(errors),
                    self.assertRaises(SystemExit),
                ):
                    proxy.main([])
                self.assertIn("foundry-local-proxy setup", errors.getvalue())

        # Setup itself repairs the file.
        self.assertEqual(self.cli(*self.flags())[0], 0)
        self.assertEqual(settings.saved_port(), self.port)

    def test_a_damaged_proxy_key_is_reported(self):
        path = proxy.default_key_path()
        path.parent.mkdir(parents=True)
        path.write_text("broken", encoding="ascii")

        status, output = self.cli(*self.flags())

        self.assertEqual(status, 1)
        self.assertIn("Invalid local proxy key", output)


class OfflineTests(SetupTestCase):
    @override
    def setUp(self):
        super().setUp()
        self.key_file = self.root / "key"
        self.key_file.write_text(KEYS["key1"] + "\n", encoding="utf-8")
        self.snapshot = self.root / "snapshot.json"
        row = {
            "name": "astra",
            "state": "Succeeded",
            "model": "test-model",
            "format": "OpenAI",
            "responses": True,
            "limits": {"tpm": 1000},
        }
        document = {
            "schema": foundry_deployments.SNAPSHOT_SCHEMA,
            "endpoint": ENDPOINT,
            "account": "elsewhere",
            "synced_at": datetime.now(UTC).isoformat(),
            "deployments": {"astra": row},
        }
        self.snapshot.write_text(json.dumps(document), encoding="utf-8")

    def flags(self, *, endpoint=ENDPOINT, key="", snapshot=None):
        return (
            *("--endpoint", endpoint),
            *("--key-file", key or str(self.key_file)),
            *("--snapshot", str(snapshot or self.snapshot)),
            *("--port", str(self.port)),
        )

    def assert_offline_configured(self):
        saved = self.credentials()
        self.assertEqual(saved, {"endpoint": ENDPOINT, "api_key": KEYS["key1"]})
        config, _ = proxy.prepare_proxy(None)
        self.assertEqual([r["model_name"] for r in config["model_list"]], ["astra"])
        self.assertEqual(self.azure.sent, [])

    def test_files_configure_the_proxy_without_contacting_azure(self):
        status, output = self.cli(*self.flags())

        self.assertEqual(status, 0, output)
        self.assert_offline_configured()

    def test_the_key_can_come_from_standard_input(self):
        with mock.patch.object(sys, "stdin", io.StringIO(KEYS["key1"] + "\n")):
            status, output = self.cli(*self.flags(key="-"))

        self.assertEqual(status, 0, output)
        self.assert_offline_configured()

    def test_unusable_files_leave_nothing_behind(self):
        self.root.joinpath("two").write_text("two words", encoding="utf-8")
        broken = self.root / "broken.json"
        broken.write_text("{}", encoding="utf-8")

        for flags in (
            self.flags(endpoint="https://other.openai.azure.com"),
            self.flags(endpoint="http://my-foundry.openai.azure.com"),
            self.flags(snapshot=broken),
            self.flags(snapshot=self.root / "absent"),
            self.flags(key=str(self.root / "two")),
            self.flags(key=str(self.root / "absent")),
        ):
            with self.subTest(flags=flags):
                self.assertEqual(self.cli(*flags)[0], 1)
                self.assert_nothing_saved()

    def test_flags_must_be_complete_and_not_mixed(self):
        status, output = self.cli("--endpoint", ENDPOINT)
        self.assertEqual(status, 1)
        self.assertIn("--key-file, --snapshot, --port", output)

        status, output = self.cli(*self.flags(), "--name", "my-foundry")
        self.assertEqual(status, 1)
        self.assertIn("--name cannot be combined", output)


class ScreenTests(SetupTestCase):
    """The real dialogs, driven by key presses."""

    def press(self, answers, *flags):
        """Run setup, giving each screen its keys as it appears.

        A screen without an answer fails instead of waiting, and so does an
        answer without a screen.
        """
        remaining = list(answers)
        run = Application.run

        def answer_and_run(application, *args, **options):
            self.assertTrue(remaining, "an unexpected screen appeared")
            pipe.send_text(remaining.pop(0))
            return run(application, *args, **options)

        terminal = mock.Mock(isatty=lambda: True)
        with (
            mock.patch.object(
                foundry_setup, "sys", mock.Mock(stdin=terminal, stdout=terminal)
            ),
            mock.patch.object(Application, "run", answer_and_run),
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            result = self.cli(*flags)

        self.assertEqual(remaining, [])
        return result

    @property
    def type_port(self):
        """Clear the suggested port, type this test's, and go on."""
        return f"\x01\x0b{self.port}{ACCEPT}"

    def test_every_question_is_answered_by_keys(self):
        keys = PICK, DOWN + PICK, self.type_port, ENTER, ENTER

        status, output = self.press(keys)

        self.assertEqual(status, 0, output)
        self.assert_configured("other")
        self.assertEqual(self.azure.rules, [{"value": "9.9.9.9"}, {"value": MY_IP}])

    def test_a_single_choice_or_an_admitted_address_is_not_asked(self):
        self.azure.subscriptions.pop()
        self.azure.accounts.pop()
        self.azure.rules = [{"value": "8.8.8.0/24"}]

        status, output = self.press([self.type_port, ENTER])

        self.assertEqual(status, 0, output)
        self.assert_configured()
        self.assertEqual(self.azure.writes, [])

    def test_flags_answer_their_questions(self):
        flags = (*ACCOUNT, "--port", str(self.port), "--firewall", "keep")

        status, output = self.press([ENTER], *flags)

        self.assertEqual(status, 0, output)
        self.assert_configured()

        status, output = self.press([ENTER], *ACCOUNT[:2], *ACCOUNT[4:], *flags[6:])
        self.assertEqual(status, 0, output)

    def test_leaving_any_screen_changes_nothing(self):
        leave = TAB + TAB + ENTER
        for keys in (
            [leave],
            [PICK, leave],
            [PICK, PICK, leave],
            [PICK, PICK, self.type_port, ENTER, CANCEL],
        ):
            with self.subTest(keys=keys):
                status, output = self.press(keys)

                self.assertEqual(status, 0, output)
                self.assertIn("cancelled", output)
                self.assert_nothing_saved()

    def test_declining_the_firewall_question_still_configures_the_rest(self):
        keys = PICK, PICK, self.type_port, CANCEL, ENTER

        status, output = self.press(keys)

        self.assertEqual(status, 0, output)
        self.assert_configured()
        self.assertEqual(self.azure.writes, [])

    def test_a_missing_sign_in_is_offered_first(self):
        self.azure.signed_in = False
        self.azure.subscriptions.pop()
        self.azure.accounts.pop()

        def login(args):
            self.assertEqual(args.method, "browser")
            self.azure.signed_in = True

        with mock.patch.object(foundry_login, "login", side_effect=login):
            status, output = self.press([DOWN + PICK, self.type_port, ENTER, ENTER])

        self.assertEqual(status, 0, output)
        self.assert_configured()

    def test_an_empty_subscription_or_sign_in_says_what_to_do(self):
        self.azure.accounts = []
        status, output = self.press([PICK])
        self.assertEqual(status, 1)
        self.assertIn("foundry-local-proxy deploy", output)

        self.azure.subscriptions = []
        status, output = self.press([])
        self.assertEqual(status, 1)
        self.assertIn("foundry-local-proxy login --tenant", output)

    def test_an_unknown_public_address_skips_the_firewall(self):
        refused = foundry.FoundryError("offline")

        with mock.patch.object(foundry_azure, "egress_ip", side_effect=refused):
            status, output = self.press([PICK, PICK, self.type_port, ENTER])

        self.assertEqual(status, 0, output)
        self.assertIn("skipping the firewall", output)
        self.assertEqual(self.azure.writes, [])


if __name__ == "__main__":
    unittest.main()
