from contextlib import redirect_stdout
import copy
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
from typing import Any, override
import unittest
from unittest import mock

from foundry_local_proxy import foundry, foundry_account, foundry_deploy, paths
from foundry_local_proxy import foundry_azure as transport
from foundry_local_proxy import foundry_firewall as firewall

SUB, GROUP, NAME = (
    "12345678-1234-1234-1234-123456789abc",
    "Resource.Group",
    "my-foundry",
)
OLD, NEW = "8.8.8.8", "1.1.1.1"
OMITTED = object()
ACCOUNT_ID = (
    f"/subscriptions/{SUB}/resourceGroups/{GROUP}"
    f"/providers/Microsoft.CognitiveServices/accounts/{NAME}"
)


class FakeAzure:
    """An in-memory stand-in for the requests that the firewall code makes."""

    def __init__(self, rules=None):
        # Any: some tests replace it with a malformed value.
        self.acl: Any = {
            "defaultAction": "Deny",
            "ipRules": rules or [],
            "virtualNetworkRules": [{"id": "/subscriptions/example/subnets/s"}],
            "bypass": "AzureServices",
        }
        self.public_network_access: object = "Enabled"

        # (action, address) for every account request, in order. The address is
        # None for "show".
        self.calls = []

        # Set to (action, "before" or "after") to fail that change once.
        self.fail = None

        # ARM deployment name to its state, and to its list of operations.
        self.deployment_status = {}
        self.operations = {}

    def __call__(self, method, path, api_version, *, body=None, **_):
        if "/Microsoft.Resources/deployments/" in path:
            return self._deployment(path)

        assert path == ACCOUNT_ID, path

        if method == "GET":
            self.calls.append(("show", None))
            return self._show()

        assert method == "PATCH"
        self._replace_acl(body)

    def _deployment(self, path):
        name = path.split("/deployments/")[1].removesuffix("/operations")
        if path.endswith("/operations"):
            return {"value": [{"properties": row} for row in self.operations[name]]}

        if name not in self.deployment_status:
            entries = (transport.ErrorEntry("DeploymentNotFound"),)
            raise transport.AzureError("not found", entries, 404)
        return {"properties": {"provisioningState": self.deployment_status[name]}}

    def _show(self):
        properties: dict[str, object] = {
            "networkAcls": copy.deepcopy(self.acl),
            "provisioningState": "Succeeded",
        }

        if self.public_network_access is not OMITTED:
            properties["publicNetworkAccess"] = self.public_network_access

        return {"properties": properties}

    def _replace_acl(self, body):
        # Only the network settings are sent, so nothing else can change.
        assert list(body) == ["properties"]
        assert list(body["properties"]) == ["networkAcls"]
        acl = body["properties"]["networkAcls"]

        before = [rule["value"] for rule in self.acl["ipRules"] or []]
        after = [rule["value"] for rule in acl["ipRules"]]
        action = "add" if len(after) > len(before) else "remove"
        (address,) = set(before) ^ set(after)
        self.calls.append((action, address))

        self._fail_if_requested(action, "before")
        self.acl = copy.deepcopy(acl)
        self._fail_if_requested(action, "after")

    def _fail_if_requested(self, action, moment):
        if self.fail == (action, moment):
            self.fail = None
            raise foundry.FoundryError(f"simulated failure {moment} mutation")


class FirewallTests(unittest.TestCase):
    @override
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.azure = FakeAzure(
            [{"value": OLD + "/32"}, {"value": "9.9.9.0/24"}, {"value": "4.2.2.2"}]
        )
        self.enterContext(
            mock.patch.object(transport, "request", side_effect=self.azure)
        )
        self.enterContext(mock.patch.object(foundry_deploy, "register_providers"))

    def update(self, **kwargs):
        return firewall.update(self.root, SUB, GROUP, NAME, **kwargs)

    def remember(self, ip=OLD):
        with firewall.deployment(self.root, SUB, GROUP, NAME, ip) as begin:
            begin()

    def state_path(self, group=GROUP):
        return firewall._state_path(self.root, firewall._target(SUB, group, NAME))

    def test_add_before_remove_and_preserve_acl_and_idempotence(self):
        self.remember()
        before = copy.deepcopy(self.azure.acl)

        self.assertEqual(self.update(public_ip=NEW), NEW)

        actions = [action for action, _ in self.azure.calls]

        self.assertLess(actions.index("add"), actions.index("remove"))

        self.assertIn(("remove", OLD + "/32"), self.azure.calls)
        self.assertEqual(
            self.azure.acl["ipRules"], [*before["ipRules"][1:], {"value": NEW}]
        )

        for key in ("defaultAction", "virtualNetworkRules", "bypass"):
            self.assertEqual(self.azure.acl[key], before[key])

        self.azure.calls.clear()
        self.update(public_ip=NEW)

        self.assertFalse(
            any(action in ("add", "remove") for action, _ in self.azure.calls)
        )
        self.assertEqual(json.loads(self.state_path().read_text())["managed"], NEW)

    def test_adoption_requires_old_and_never_guesses(self):
        with self.assertRaises(foundry.FoundryError):
            self.update(public_ip=NEW)

        self.assertEqual([x[0] for x in self.azure.calls], ["show"])

        with self.assertRaisesRegex(foundry.FoundryError, "does not match"):
            self.update(public_ip=NEW, old_ip="4.2.2.3")

        self.update(public_ip=NEW, old_ip=OLD)

        self.assertIn({"value": "4.2.2.2"}, self.azure.acl["ipRules"])
        self.assertIn({"value": "9.9.9.0/24"}, self.azure.acl["ipRules"])

        with self.assertRaises(foundry.FoundryError):
            self.update(public_ip=OLD, old_ip="4.2.2.2")

    def test_a_second_machine_can_add_its_rule_next_to_the_others(self):
        before = copy.deepcopy(self.azure.acl["ipRules"])

        self.update(public_ip=NEW, keep_existing=True)

        self.assertEqual(self.azure.acl["ipRules"], [*before, {"value": NEW}])

        # From then on only this machine's own rule is replaced.
        self.update(public_ip="4.4.4.4", keep_existing=True)

        self.assertEqual(self.azure.acl["ipRules"], [*before, {"value": "4.4.4.4"}])

    def test_addresses_already_admitted_are_recognized(self):
        account = foundry_account.Target(SUB, GROUP, NAME)

        for address, expected in ((OLD, True), ("9.9.9.7", True), (NEW, False)):
            self.assertIs(firewall.is_allowed(account, address), expected)

        self.azure.acl["defaultAction"] = "Allow"
        self.assertTrue(firewall.is_allowed(account, NEW))

        self.azure.acl = {"ipRules": []}
        with self.assertRaises(foundry.FoundryError):
            firewall.is_allowed(account, NEW)

    def test_empty_acl_and_existing_new_rule(self):
        self.azure.acl["ipRules"] = None
        self.azure.acl["virtualNetworkRules"] = None

        self.assertEqual(self.update(public_ip=NEW), NEW)
        self.assertIsNone(self.azure.acl["virtualNetworkRules"])

        self.azure.calls.clear()
        self.update(public_ip=NEW)

        self.assertNotIn("add", [x[0] for x in self.azure.calls])

    def test_existing_new_rule_is_not_adopted_even_after_retry(self):
        self.remember()
        unrelated = {"value": "4.2.2.2"}
        self.azure.fail = ("remove", "after")

        with self.assertRaises(foundry.FoundryError):
            self.update(public_ip=unrelated["value"])

        self.update(public_ip=unrelated["value"])
        self.update(public_ip=NEW)

        self.assertIn(unrelated, self.azure.acl["ipRules"])
        self.assertNotIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])

    def test_legacy_record_cannot_authorize_unconfirmed_removal(self):
        self.remember()
        path = self.state_path()
        data = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(data, version=1)), encoding="utf-8")

        with self.assertRaisesRegex(foundry.FoundryError, "Specify --old-ip"):
            self.update(public_ip=NEW)

        self.assertEqual([action for action, _ in self.azure.calls], ["show"])

        self.update(public_ip=NEW, old_ip=OLD)

        self.assertNotIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])

    def test_legacy_pending_update_requires_confirmation_before_removing_old_rule(self):
        self.remember()
        path = self.state_path()
        data = json.loads(path.read_bytes())
        path.write_text(
            json.dumps(dict(data, version=1, pending={"old": OLD, "new": NEW})),
            encoding="utf-8",
        )

        with self.assertRaisesRegex(foundry.FoundryError, f"--old-ip {OLD}"):
            self.update(public_ip=NEW)

        self.assertEqual([action for action, _ in self.azure.calls], ["show"])

        self.update(public_ip=NEW, old_ip=OLD)

        self.assertNotIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])

    def test_explicitly_adopt_existing_rule_without_changing_remote_rules(self):
        self.update(public_ip=OLD, old_ip=OLD)

        self.assertFalse(any(action != "show" for action, _ in self.azure.calls))

        self.update(public_ip=NEW)

        self.assertNotIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])

    def test_failed_mutations_retry_after_ambiguous_outcomes(self):
        for action in ("add", "remove"):
            for when in ("before", "after"):
                with self.subTest(action=action, when=when):
                    root = self.root / (action + when)
                    azure = FakeAzure([{"value": OLD + "/32"}, {"value": "9.9.9.0/24"}])

                    with mock.patch.object(transport, "request", side_effect=azure):
                        with firewall.deployment(root, SUB, GROUP, NAME, OLD) as begin:
                            begin()

                        azure.fail = (action, when)

                        with self.assertRaises(foundry.FoundryError):
                            firewall.update(root, SUB, GROUP, NAME, public_ip=NEW)

                        if action == "add":
                            self.assertIn({"value": OLD + "/32"}, azure.acl["ipRules"])

                        with self.assertRaises(foundry.FoundryError):
                            firewall.update(root, SUB, GROUP, NAME, public_ip="4.2.2.2")

                        firewall.update(root, SUB, GROUP, NAME, public_ip=NEW)

                    self.assertEqual(
                        azure.acl["ipRules"],
                        [{"value": "9.9.9.0/24"}, {"value": NEW}],
                    )

    def test_unconfirmed_add_never_removes_old(self):
        self.remember()
        real_azure = self.azure

        def stale_add(method, path, api_version, **options):
            if method == "PATCH":
                real_azure.calls.append(("add", NEW))
                return None

            return real_azure(method, path, api_version, **options)

        with (
            mock.patch.object(transport, "request", side_effect=stale_add),
            self.assertRaises(foundry.FoundryError),
        ):
            self.update(public_ip=NEW)

        self.assertIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])
        self.assertNotIn("remove", [action for action, _ in self.azure.calls])

        self.update(public_ip=NEW)

    def test_disabled_public_access_preserves_rules_and_ownership(self):
        self.remember()
        self.azure.public_network_access = "Disabled"
        state = self.state_path().read_bytes()
        self.azure.acl["ipRules"].append({"value": NEW + "/32"})

        with self.assertRaisesRegex(foundry.FoundryError, "cannot grant public access"):
            self.update(public_ip=NEW)

        self.assertEqual([action for action, _ in self.azure.calls], ["show"])
        self.assertEqual(self.state_path().read_bytes(), state)
        self.assertIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])

    def interrupt_deployment(self, ip, status):
        """Journal a deployment to ``ip`` that stops before it can report success."""

        with (
            self.assertRaises(KeyboardInterrupt),
            firewall.deployment(self.root, SUB, GROUP, NAME, ip) as begin,
        ):
            deployment_name = begin()
            raise KeyboardInterrupt

        self.azure.deployment_status[deployment_name] = status
        self.azure.operations[deployment_name] = []

    def test_redeploy_recovers_interrupted_deployment_while_public_access_disabled(
        self,
    ):
        for status in ("Succeeded", "Failed"):
            with self.subTest(status=status):
                self.azure.public_network_access = "Enabled"
                self.remember()
                self.interrupt_deployment(NEW, status)
                self.azure.public_network_access = "Disabled"

                self.remember("4.4.4.4")

                state = json.loads(self.state_path().read_text())

                self.assertEqual(state["managed"], "4.4.4.4")
                self.assertIsNone(state["pending"])

    def test_update_refuses_disabled_public_access_after_interrupted_deployment(self):
        self.remember()
        self.interrupt_deployment(NEW, "Failed")
        self.azure.public_network_access = "Disabled"
        self.azure.calls.clear()

        with self.assertRaisesRegex(foundry.FoundryError, "cannot grant public access"):
            self.update(public_ip=NEW)

        self.assertNotIn("add", [action for action, _ in self.azure.calls])
        self.assertNotIn("remove", [action for action, _ in self.azure.calls])

    def test_unreported_public_network_access_means_enabled(self):
        for value, ip in ((None, NEW), (OMITTED, "4.4.4.4")):
            with self.subTest(value=value):
                self.azure.public_network_access = "Enabled"
                self.remember()
                self.azure.public_network_access = value

                self.assertEqual(self.update(public_ip=ip, old_ip=OLD), ip)

    def test_persist_failure_before_and_after_mutation(self):
        self.remember()
        actual_save = firewall._save
        calls = 0

        def save(*args):
            nonlocal calls
            calls += 1

            if calls == 2:
                raise OSError("disk full")

            return actual_save(*args)

        with (
            mock.patch.object(firewall, "_save", side_effect=save),
            self.assertRaises(OSError),
        ):
            self.update(public_ip=NEW)

        self.assertEqual(
            json.loads(self.state_path().read_text())["pending"],
            {"old": OLD, "new": NEW, "manage_new": True},
        )

        self.update(public_ip=NEW)

        self.assertEqual(json.loads(self.state_path().read_text())["managed"], NEW)

        with mock.patch.object(firewall, "_save", side_effect=OSError("disk full")):
            self.azure.calls.clear()

            with self.assertRaises(OSError):
                self.update(public_ip=OLD)

            self.assertNotIn("add", [x[0] for x in self.azure.calls])

    def test_malformed_rules_and_state_fail_closed(self):
        self.remember()

        for acl in (
            None,
            {"defaultAction": "Deny", "ipRules": [{"value": "garbage"}]},
            {"defaultAction": "invalid", "ipRules": []},
        ):
            self.azure.acl = acl
            self.azure.calls.clear()

            with self.assertRaises(foundry.FoundryError):
                self.update(public_ip=NEW)

            self.assertEqual([x[0] for x in self.azure.calls], ["show"])

        for state in (b'{"broken": true}', b"not json", b"\xff\xfe not text"):
            self.state_path().write_bytes(state)
            self.azure.calls.clear()

            with self.subTest(state), self.assertRaises(foundry.FoundryError):
                self.update(public_ip=NEW)

            self.assertEqual(self.azure.calls, [])

    def test_invalid_inputs_and_target_isolation(self):
        for bad in (
            "127.0.0.1",
            "10.0.0.1",
            "224.0.0.1",
            "8.8.8.8/32",
            "::1",
            "nope",
            "",
        ):
            with self.subTest(bad=bad), self.assertRaises(foundry.FoundryError):
                self.update(public_ip=bad)

        self.assertFalse(self.azure.calls)

        self.remember()

        self.assertEqual(
            firewall._state_path(
                self.root, firewall._target(SUB.upper(), GROUP.lower(), NAME.upper())
            ),
            self.state_path(),
        )
        self.assertNotEqual(self.state_path("another-group"), self.state_path())

        if os.name != "nt":
            self.assertEqual(self.state_path().stat().st_mode & 0o777, 0o600)

    def test_discovery_and_error_handling_are_mocked(self):
        self.remember()
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = (NEW + "\n").encode("ascii")

        with mock.patch.object(
            transport.urllib.request, "urlopen", return_value=response
        ) as get:
            self.update()

        get.assert_called_once_with("https://api.ipify.org", timeout=10)

        with (
            mock.patch.object(transport.urllib.request, "urlopen", side_effect=OSError),
            self.assertRaises(foundry.FoundryError),
        ):
            self.update()

    def test_only_a_missing_deployment_counts_as_never_submitted(self):
        """A missing resource group may be a mistake, so it settles nothing."""
        self.remember()
        self.interrupt_deployment(NEW, "Running")
        entries = (transport.ErrorEntry("ResourceGroupNotFound"),)
        refusal = transport.AzureError("no such group", entries, 404)

        with (
            mock.patch.object(transport, "request", side_effect=refusal),
            self.assertRaisesRegex(foundry.FoundryError, "no such group"),
        ):
            self.remember(NEW)

    def test_concurrent_operation_rejected_and_lock_released(self):
        with (
            firewall._locked(self.state_path()),
            self.assertRaises(BlockingIOError),
        ):
            self.remember()

        self.remember()

    def test_partial_deploy_recovers_account_acl_after_model_failure(self):
        self.remember()
        unrelated = self.azure.acl["ipRules"][1:]

        def deploy(method, path, api_version, **_):
            if method != "PUT":
                return None  # The group and the account exist.

            deployment_name = path.rpartition("/")[2]
            journal = json.loads(self.state_path().read_bytes())

            self.assertEqual(
                journal["pending"], {"deployment": deployment_name, "new": NEW}
            )

            self.azure.deployment_status[deployment_name] = "Failed"
            self.azure.operations[deployment_name] = [
                {
                    "targetResource": {"id": ACCOUNT_ID.upper()},
                    "provisioningOperation": "Create",
                    "provisioningState": "Succeeded",
                },
                {
                    "targetResource": {"id": ACCOUNT_ID + "/deployments/astra"},
                    "provisioningOperation": "Create",
                    "provisioningState": "Failed",
                },
            ]
            self.azure.acl["ipRules"] = [{"value": NEW + "/32"}, *unrelated]
            raise foundry.FoundryError("simulated model deployment failure")

        with (
            mock.patch.object(paths, "state_root", return_value=self.root),
            mock.patch.object(transport, "request", side_effect=deploy),
            redirect_stdout(StringIO()),
        ):
            args = foundry.parser().parse_args(
                [
                    "deploy",
                    "--subscription",
                    SUB,
                    "--resource-group",
                    GROUP,
                    "--name",
                    NAME,
                    "--public-ip",
                    NEW,
                    "--capacity",
                    "10",
                    "--allow-existing-account",
                ]
            )

            with self.assertRaisesRegex(
                foundry.FoundryError, "model deployment failure"
            ):
                foundry_deploy.deploy(args)

        self.update(public_ip=OLD)

        self.assertEqual(self.azure.acl["ipRules"], [*unrelated, {"value": OLD}])

    def test_explained_quota_failure_leaves_the_journal_and_next_deploy_working(self):
        self.remember()
        refusal = {
            "error": {
                "code": "DeploymentFailed",
                "message": "wrapper with SECRET-DETAIL",
                "details": [{"code": "InsufficientQuota", "message": "SECRET"}],
            }
        }
        attempts = []

        def deploy(method, path, api_version, **options):
            if method != "PUT":
                if "/deployments/" in path:
                    # Recovery, or waiting for the deployment to finish.
                    return self.azure(method, path, api_version, **options)
                return None  # The group and the account exist.

            name = path.rpartition("/")[2]
            attempts.append(name)
            self.azure.operations[name] = []

            if len(attempts) == 1:
                self.azure.deployment_status[name] = "Failed"
                entries = transport.error_entries(refusal)
                raise transport.failure("deploy the template", entries, 400)

            self.azure.deployment_status[name] = "Succeeded"

        args = foundry.parser().parse_args(
            [
                "deploy",
                "--subscription",
                SUB,
                "--resource-group",
                GROUP,
                "--name",
                NAME,
                "--public-ip",
                NEW,
                "--capacity",
                "10",
                "--allow-existing-account",
            ]
        )

        with (
            mock.patch.object(paths, "state_root", return_value=self.root),
            mock.patch.object(transport, "request", side_effect=deploy),
            redirect_stdout(StringIO()),
        ):
            with self.assertRaises(foundry.FoundryError) as error:
                foundry_deploy.deploy(args)

            message = str(error.exception)
            pending = json.loads(self.state_path().read_bytes())["pending"]

            # The cause is explained, Azure's own text is not repeated, and the
            # journal still records the interrupted request.
            self.assertIn("InsufficientQuota (quota exhausted)", message)
            self.assertNotIn("SECRET", message)
            self.assertEqual(pending, {"deployment": attempts[0], "new": NEW})

            foundry_deploy.deploy(args)

        state = json.loads(self.state_path().read_bytes())

        self.assertEqual(len(attempts), 2)
        self.assertNotEqual(attempts[0], attempts[1])
        self.assertEqual((state["managed"], state["pending"]), (NEW, None))

    def test_interrupted_arm_does_not_adopt_unconfirmed_rule_or_race_running_write(
        self,
    ):
        self.remember()
        existing = "4.2.2.2"

        with (
            self.assertRaises(KeyboardInterrupt),
            firewall.deployment(self.root, SUB, GROUP, NAME, existing) as begin,
        ):
            deployment_name = begin()
            raise KeyboardInterrupt

        with self.assertRaisesRegex(foundry.FoundryError, "was not found"):
            self.update(public_ip=NEW)

        self.assertEqual(self.azure.calls, [])

        self.azure.deployment_status[deployment_name] = "Running"

        with self.assertRaisesRegex(foundry.FoundryError, "not confirmed finished"):
            self.update(public_ip=NEW, old_ip=existing)

        self.assertEqual(self.azure.calls, [])

        self.azure.deployment_status[deployment_name] = "Failed"
        self.azure.operations[deployment_name] = [
            {
                "targetResource": {"id": ACCOUNT_ID},
                "provisioningOperation": "Read",
                "provisioningState": "Succeeded",
            },
            {
                "targetResource": {"id": ACCOUNT_ID + "/deployments/astra"},
                "provisioningOperation": "Create",
                "provisioningState": "Succeeded",
            },
        ]

        with self.assertRaisesRegex(
            foundry.FoundryError, f"confirm with --old-ip {existing}"
        ):
            self.update(public_ip=NEW)

        self.assertTrue(all(action == "show" for action, _ in self.azure.calls))
        self.assertIn({"value": existing}, self.azure.acl["ipRules"])

        self.update(public_ip=NEW, old_ip=existing)

        self.assertNotIn({"value": existing}, self.azure.acl["ipRules"])
        self.assertIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])

    def test_deploy_then_firewall_reuses_managed_ip_and_selected_account(self):
        group_flags = [
            "--subscription",
            "dev subscription",
            "--resource-group",
            GROUP,
            "--name",
            NAME,
        ]
        target = {
            "target": {"subscription": SUB, "resource_group": GROUP, "name": NAME},
            "endpoint": "https://my-foundry.openai.azure.com",
            "api_key": "test-only",
        }

        with (
            mock.patch.object(paths, "state_root", return_value=self.root),
            redirect_stdout(StringIO()),
        ):
            path = foundry_account.credentials_path()
            path.parent.mkdir()
            path.write_text(json.dumps(target))

            with mock.patch.object(
                transport,
                "request",
                side_effect=[
                    {
                        "value": [
                            {"subscriptionId": SUB, "displayName": "Dev Subscription"}
                        ]
                    },
                    None,
                    None,
                    None,
                    {"properties": {"provisioningState": "Succeeded"}},
                ],
            ):
                self.assertEqual(
                    foundry.main(
                        [
                            "deploy",
                            *group_flags,
                            "--public-ip",
                            OLD,
                            "--allow-existing-account",
                        ]
                    ),
                    0,
                )

            self.assertEqual(foundry.main(["firewall", "--public-ip", NEW]), 0)

        self.assertNotIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])
        self.assertIn({"value": "9.9.9.0/24"}, self.azure.acl["ipRules"])


if __name__ == "__main__":
    unittest.main()
