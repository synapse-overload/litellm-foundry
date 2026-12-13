from contextlib import redirect_stdout
import copy
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from scripts import foundry, foundry_azure as transport, foundry_firewall as firewall


SUB, GROUP, NAME = "12345678-1234-1234-1234-123456789abc", "Resource.Group", "my-foundry"
OLD, NEW = "8.8.8.8", "1.1.1.1"
ACCOUNT_ID = f"/subscriptions/{SUB}/resourceGroups/{GROUP}/providers/Microsoft.CognitiveServices/accounts/{NAME}"


class FakeAzure:
    def __init__(self, rules=None):
        self.acl = {"defaultAction": "Deny", "ipRules": rules or [],
                    "virtualNetworkRules": [{"id": "/subscriptions/example/subnets/s"}],
                    "bypass": "AzureServices"}
        self.calls = []
        self.fail = None
        self.deployment_status = {}
        self.operations = {}

    def __call__(self, args, subscription, output="json"):
        assert subscription == SUB
        if args[:3] == ["deployment", "group", "list"]:
            deployment_name = args[-1].split("'")[1]
            status = self.deployment_status.get(deployment_name)
            return [{"state": status}] if status else []
        if args[:4] == ["deployment", "operation", "group", "list"]:
            return self.operations[args[args.index("--name") + 1]]
        assert args[args.index("--name") + 1] == NAME
        assert args[args.index("--resource-group") + 1] == GROUP
        action = args[3] if args[2] == "network-rule" else "show"
        self.calls.append((action, args[:]))
        if action == "show":
            return {"properties": {"networkAcls": copy.deepcopy(self.acl)}}
        assert output == "none"
        ip = args[args.index("--ip-address") + 1]
        if self.fail == (action, "before"):
            self.fail = None
            raise foundry.FoundryError("simulated failure before mutation")
        if action == "add":
            if self.acl["ipRules"] is None:
                self.acl["ipRules"] = []
            self.acl["ipRules"].append({"value": ip + "/32"})
        elif action == "remove":
            self.acl["ipRules"] = [r for r in self.acl["ipRules"] if r["value"] != ip]
        else:
            raise AssertionError(action)
        if self.fail == (action, "after"):
            self.fail = None
            raise foundry.FoundryError("simulated failure after mutation")


class FirewallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.azure = FakeAzure([{"value": OLD + "/32"}, {"value": "9.9.9.0/24"},
                                {"value": "4.2.2.2"}])
        self.enterContext(mock.patch.object(transport, "az", side_effect=self.azure))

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
        remove_args = next(args for action, args in self.azure.calls if action == "remove")
        self.assertEqual(remove_args[-1], OLD + "/32")
        self.assertEqual(self.azure.acl["ipRules"], before["ipRules"][1:] + [{"value": NEW + "/32"}])
        for key in ("defaultAction", "virtualNetworkRules", "bypass"):
            self.assertEqual(self.azure.acl[key], before[key])
        self.azure.calls.clear()
        self.update(public_ip=NEW)
        self.assertFalse(any(action in ("add", "remove") for action, _ in self.azure.calls))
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
        path.write_text(json.dumps(dict(data, version=1, pending={"old": OLD, "new": NEW})), encoding="utf-8")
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
                    with mock.patch.object(transport, "az", side_effect=azure):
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
                    self.assertEqual(azure.acl["ipRules"], [{"value": "9.9.9.0/24"},
                                                            {"value": NEW + "/32"}])

    def test_unconfirmed_add_never_removes_old(self):
        self.remember()
        real_azure = self.azure

        def stale_add(args, subscription, output="json"):
            if args[:4] == ["cognitiveservices", "account", "network-rule", "add"]:
                real_azure.calls.append(("add", args))
                return None
            return real_azure(args, subscription, output)

        with mock.patch.object(transport, "az", side_effect=stale_add):
            with self.assertRaises(foundry.FoundryError):
                self.update(public_ip=NEW)
        self.assertIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])
        self.assertNotIn("remove", [action for action, _ in self.azure.calls])
        self.update(public_ip=NEW)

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

        with mock.patch.object(firewall, "_save", side_effect=save):
            with self.assertRaises(OSError):
                self.update(public_ip=NEW)
        self.assertEqual(json.loads(self.state_path().read_text())["pending"],
                         {"old": OLD, "new": NEW, "manage_new": True})
        self.update(public_ip=NEW)
        self.assertEqual(json.loads(self.state_path().read_text())["managed"], NEW)
        with mock.patch.object(firewall, "_save", side_effect=OSError("disk full")):
            self.azure.calls.clear()
            with self.assertRaises(OSError):
                self.update(public_ip=OLD)
            self.assertNotIn("add", [x[0] for x in self.azure.calls])

    def test_malformed_rules_and_state_fail_closed(self):
        self.remember()
        for acl in (None, {"defaultAction": "Deny", "ipRules": [{"value": "garbage"}]},
                    {"defaultAction": "invalid", "ipRules": []}):
            self.azure.acl = acl
            self.azure.calls.clear()
            with self.assertRaises(foundry.FoundryError):
                self.update(public_ip=NEW)
            self.assertEqual([x[0] for x in self.azure.calls], ["show"])
        self.state_path().write_text('{"broken": true}', encoding="utf-8")
        self.azure.calls.clear()
        with self.assertRaises(foundry.FoundryError):
            self.update(public_ip=NEW)
        self.assertEqual(self.azure.calls, [])

    def test_invalid_inputs_and_target_isolation(self):
        for bad in ("127.0.0.1", "10.0.0.1", "224.0.0.1", "8.8.8.8/32", "::1", "nope", ""):
            with self.subTest(bad=bad), self.assertRaises(foundry.FoundryError):
                self.update(public_ip=bad)
        self.assertFalse(self.azure.calls)
        self.remember()
        self.assertEqual(firewall._state_path(self.root, firewall._target(SUB.upper(), GROUP.lower(), NAME.upper())),
                         self.state_path())
        self.assertNotEqual(self.state_path("another-group"), self.state_path())
        if os.name != "nt":
            self.assertEqual(self.state_path().stat().st_mode & 0o777, 0o600)

    def test_discovery_and_error_handling_are_mocked(self):
        self.remember()
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = (NEW + "\n").encode("ascii")
        with mock.patch.object(transport.urllib.request, "urlopen", return_value=response) as get:
            self.update()
        get.assert_called_once_with("https://api.ipify.org", timeout=10)
        with mock.patch.object(transport.urllib.request, "urlopen", side_effect=OSError):
            with self.assertRaises(foundry.FoundryError):
                self.update()

    def test_concurrent_operation_rejected_and_lock_released(self):
        with firewall._locked(self.state_path()):
            with self.assertRaises(BlockingIOError):
                self.remember()
        self.remember()

    def test_partial_deploy_recovers_account_acl_after_model_failure(self):
        self.remember()
        unrelated = self.azure.acl["ipRules"][1:]

        def deploy(command, subscription, output):
            if command[:2] == ["group", "create"]:
                return
            self.assertEqual(command[:3], ["deployment", "group", "create"])
            deployment_name = command[command.index("--name") + 1]
            journal = json.loads(self.state_path().read_bytes())
            self.assertEqual(journal["pending"], {"deployment": deployment_name, "new": NEW})
            self.azure.deployment_status[deployment_name] = "Failed"
            self.azure.operations[deployment_name] = [
                {"resource": ACCOUNT_ID.upper(), "action": "Create", "state": "Succeeded"},
                {"resource": ACCOUNT_ID + "/deployments/astra", "action": "Create", "state": "Failed"},
            ]
            self.azure.acl["ipRules"] = [{"value": NEW + "/32"}, *unrelated]
            raise foundry.FoundryError("simulated model deployment failure")

        with (mock.patch.object(foundry, "ROOT", self.root), mock.patch.object(foundry, "az", side_effect=deploy),
              redirect_stdout(StringIO())):
            args = foundry.parser().parse_args(["deploy", "--subscription", SUB, "--resource-group", GROUP,
                                                "--name", NAME, "--public-ip", NEW, "--capacity", "10"])
            with self.assertRaisesRegex(foundry.FoundryError, "model deployment failure"):
                foundry.deploy(args)
        self.update(public_ip=OLD)
        self.assertEqual(self.azure.acl["ipRules"], [*unrelated, {"value": OLD + "/32"}])

    def test_interrupted_arm_does_not_adopt_unconfirmed_rule_or_race_running_write(self):
        self.remember()
        existing = "4.2.2.2"
        with self.assertRaises(KeyboardInterrupt), firewall.deployment(self.root, SUB, GROUP, NAME, existing) as begin:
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
            {"resource": ACCOUNT_ID, "action": "Read", "state": "Succeeded"},
            {"resource": ACCOUNT_ID + "/deployments/astra", "action": "Create", "state": "Succeeded"},
        ]
        with self.assertRaisesRegex(foundry.FoundryError, f"confirm with --old-ip {existing}"):
            self.update(public_ip=NEW)
        self.assertTrue(all(action == "show" for action, _ in self.azure.calls))
        self.assertIn({"value": existing}, self.azure.acl["ipRules"])
        self.update(public_ip=NEW, old_ip=existing)
        self.assertNotIn({"value": existing}, self.azure.acl["ipRules"])
        self.assertIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])

    def test_deploy_then_firewall_reuses_managed_ip_and_selected_account(self):
        group_flags = ["--subscription", "dev subscription", "--resource-group", GROUP, "--name", NAME]
        target = {"target": {"subscription": SUB, "resource_group": GROUP, "name": NAME},
                  "endpoint": "https://my-foundry.openai.azure.com", "api_key": "test-only"}
        with mock.patch.object(foundry, "ROOT", self.root), redirect_stdout(StringIO()):
            path = foundry.credentials_path()
            path.parent.mkdir()
            path.write_text(json.dumps(target))
            with mock.patch.object(foundry, "az", side_effect=[SUB, None, None]):
                self.assertEqual(foundry.main(["deploy", *group_flags, "--public-ip", OLD]), 0)
            self.assertEqual(foundry.main(["firewall", "--public-ip", NEW]), 0)
        self.assertNotIn({"value": OLD + "/32"}, self.azure.acl["ipRules"])
        self.assertIn({"value": "9.9.9.0/24"}, self.azure.acl["ipRules"])


if __name__ == "__main__":
    unittest.main()
