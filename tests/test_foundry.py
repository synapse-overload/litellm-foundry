import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, override
import unittest
from unittest import mock

from foundry_local_proxy import (
    foundry,
    foundry_account,
    foundry_capacity,
    foundry_deployments,
    foundry_keys,
    foundry_quotas,
    private_files,
)
from foundry_local_proxy import (
    foundry_azure as transport,
)

SUB = "12345678-1234-1234-1234-123456789abc"
OTHER_SUB = "01234567-1234-1234-1234-123456789abc"
ACCOUNT = ["--subscription", SUB, "--resource-group", "rg", "--name", "my-foundry"]
KEYS = {"key1": "test-secret-one", "key2": "test-secret-two"}


def account(name="my-foundry", subscription=SUB, group="rg", subdomain=None):
    return {
        "id": f"/subscriptions/{subscription}/resourceGroups/{group}/providers/"
        f"Microsoft.CognitiveServices/accounts/{name}",
        "properties": {"customSubDomainName": subdomain or name},
    }


def meter(value, label=None, *, limit=0, used=0):
    """One row of ``az cognitiveservices usage list``."""
    name = {"value": value}
    if label:
        name["localizedValue"] = label
    return {"name": name, "limit": limit, "currentValue": used}


class MaxQuotaAzure:
    """Azure for a --max-quota deploy: catalog, quota, capacity and ARM calls.

    Every model starts with 78 unallocated units and its own quota meter.
    """

    # One SKU constraint and one regional capacity per model, in manifest order.
    SKU_CONSTRAINTS = (
        {"minimum": 10, "maximum": 1000, "step": 5},
        {"minimum": 1, "maximum": 500, "allowedValues": [25, 50, 100]},
        {"minimum": 1, "maximum": 60, "step": 1},
        {"minimum": 1, "maximum": 500, "step": 1},
    )
    REGIONAL_CAPACITY = (73, 100, 200, 200)

    def __init__(self, models):
        self.catalog = []
        self.meters = []
        self.submitted_capacities = None
        self._regional = {}

        rows = zip(models, self.SKU_CONSTRAINTS, self.REGIONAL_CAPACITY, strict=True)
        for index, (model, constraint, available) in enumerate(rows):
            self._add_model(index, model, constraint, available)

    def _add_model(self, index, model, constraint, available):
        usage_name = f"OpenAI.GlobalStandard.tier-{index}"
        identity = {
            "format": "OpenAI",
            "name": model["name"],
            "version": model["version"],
        }
        sku = {
            "name": "GlobalStandard",
            "usageName": usage_name,
            "capacity": constraint,
        }

        self.catalog.append(
            {"kind": "AIServices", "model": {**identity, "skus": [sku]}}
        )
        self.meters.append(
            meter(usage_name, "Tokens per minute (thousands)", limit=150, used=72)
        )
        self._regional[f"modelName={model['name']}"] = identity, available

    def __call__(self, command, subscription, output="json"):
        assert subscription == SUB

        match command[:3]:
            case ["cognitiveservices", "model", "list"]:
                return self.catalog
            case ["cognitiveservices", "usage", "list"]:
                return self.meters
            case ["rest", "--method", "get"]:
                # The last two arguments are modelName=... and modelVersion=...
                return self._capacity_page(command[-2])
            case ["group", "exists", *_]:
                return False
            case ["group", "create", *_]:
                return None
            case ["deployment", "group", "create"]:
                self._record_capacities(command)
            case _:
                raise AssertionError(f"Unexpected Azure command: {command}")

    def _capacity_page(self, model_name_argument):
        identity, available = self._regional[model_name_argument]
        properties = {
            "model": identity,
            "skuName": "GlobalStandard",
            "availableCapacity": available,
        }
        return {"value": [{"location": "FRANCECENTRAL", "properties": properties}]}

    def _record_capacities(self, command):
        data = json.loads(parameter_file(command).read_bytes())
        self.submitted_capacities = data["parameters"]["modelCapacities"]["value"]


def parameter_file(command):
    """The ARM parameter file passed to a deployment as @path."""
    return Path(next(value[1:] for value in command if value.startswith("@")))


class FoundryTests(unittest.TestCase):
    @override
    def setUp(self):
        directory = self.enterContext(
            tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="tmp-foundry-")
        )
        self.root = Path(directory)
        self.enterContext(mock.patch.object(foundry_account, "ROOT", self.root))
        self.path = foundry_account.credentials_path()
        self.path.parent.mkdir()

    def cli(self, *args):
        output = io.StringIO()

        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = foundry.main(list(args))

        return status, output.getvalue()

    def saved(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def seed(self, *, slot="key1"):
        self.path.write_text(
            json.dumps(
                {
                    "target": {
                        "subscription": SUB,
                        "resource_group": "rg",
                        "name": "my-foundry",
                    },
                    "endpoint": "https://my-foundry.openai.azure.com",
                    "api_key": KEYS[slot],
                }
            ),
            encoding="utf-8",
        )

    def test_deploy_targets_subscription_and_passes_template_parameters(self):
        with (
            mock.patch.object(transport, "az", side_effect=[False, None, None]) as az,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = foundry.main(
                [
                    "deploy",
                    "--subscription",
                    SUB,
                    "--name",
                    "my-foundry",
                    "--public-ip",
                    "203.0.113.4",
                    "--capacity",
                    "12",
                ]
            )

        self.assertEqual(result, 0)
        self.assertEqual(az.call_count, 3)
        self.assertTrue(all(call.args[1] == SUB for call in az.call_args_list))
        self.assertEqual(az.call_args_list[1].args[0][:2], ["group", "create"])

        deployment = az.call_args.args[0]

        self.assertIn("foundryName=my-foundry", deployment)
        self.assertIn("allowedPublicIp=203.0.113.4", deployment)
        self.assertIn("modelCapacity=12", deployment)
        self.assertNotIn("set", deployment)

    def test_account_only_is_default_and_uses_incremental_mode(self):
        with mock.patch.object(transport, "az", side_effect=[True, [], None]) as az:
            status, output = self.cli("deploy", *ACCOUNT, "--public-ip", "203.0.113.4")

        self.assertEqual(status, 0, output)
        self.assertEqual(
            [call.args[0][:2] for call in az.call_args_list],
            [["group", "exists"], ["resource", "list"], ["deployment", "group"]],
        )

        parameters = az.call_args.args[0]

        self.assertIn("modelCapacity=0", parameters)
        self.assertEqual(parameters[parameters.index("--mode") + 1], "Incremental")

    def test_max_quota_preflights_all_models_and_passes_individual_capacities(self):
        manifest = Path(__file__).resolve().parents[1] / "foundry-models.json"
        (self.root / manifest.name).write_bytes(manifest.read_bytes())
        azure = MaxQuotaAzure(json.loads(manifest.read_bytes()))
        flags = (*ACCOUNT, "--public-ip", "203.0.113.4", "--max-quota")

        with mock.patch.object(transport, "az", side_effect=azure) as az:
            status, output = self.cli("deploy", *flags)

            self.assertEqual(status, 0, output)
            self.assertEqual(
                azure.submitted_capacities,
                {"luna": 70, "astra": 50, "sol": 60, "terra": 78},
            )
            self.assertFalse(parameter_file(az.call_args.args[0]).exists())

            # Remove one model from the catalog and exhaust another's quota.
            azure.catalog.pop()
            azure.meters[1]["currentValue"] = 150
            az.reset_mock()

            status, output = self.cli("deploy", *flags)

            self.assertEqual(status, 1, output)
            self.assertIn("astra", output)
            self.assertIn("terra", output)

            # Preflight failed, so nothing was written to Azure.
            writes = (["group", "create"], ["deployment", "group"])
            self.assertFalse(
                any(call.args[0][:2] in writes for call in az.call_args_list)
            )

    def test_max_quota_does_not_resize_existing_aliases(self):
        with (
            mock.patch.object(
                foundry_capacity,
                "maximum_capacities",
                return_value={"astra": 10},
            ),
            mock.patch.object(
                transport,
                "az",
                side_effect=[True, [account()["id"]], [{"name": "ASTRA"}]],
            ) as az,
        ):
            status, output = self.cli(
                "deploy",
                *ACCOUNT,
                "--public-ip",
                "203.0.113.4",
                "--max-quota",
                "--allow-existing-account",
            )

        self.assertEqual(status, 1, output)
        self.assertIn("will not resize", output)
        self.assertEqual(az.call_count, 3)

    # The only Azure command that needs PyYAML, so plain Python 3.13 skips it.
    @unittest.skipUnless(importlib.util.find_spec("yaml"), "PyYAML is not installed")
    def test_render_config_exports_yaml_from_explicit_account_without_keys(self):
        import yaml

        policy = Path(__file__).resolve().parents[1] / "litellm.policy.yaml"
        (self.root / policy.name).write_bytes(policy.read_bytes())
        deployments = [
            {
                "name": "new-route",
                "properties": {
                    "provisioningState": "Succeeded",
                    "model": {"name": "test-model", "format": "OpenAI"},
                    "capabilities": {"responses": True},
                },
            }
        ]
        details = account()
        details["properties"]["disableLocalAuth"] = True
        stdout, stderr = io.StringIO(), io.StringIO()

        with (
            mock.patch.object(
                transport, "az", side_effect=[details, deployments]
            ) as az,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            status = foundry.main(["render-config", *ACCOUNT])

        self.assertEqual(status, 0, stderr.getvalue())
        self.assertEqual(az.call_count, 2)
        self.assertFalse(self.path.exists())

        (route,) = yaml.safe_load(stdout.getvalue())["model_list"]

        self.assertEqual(route["model_name"], "new-route")
        self.assertEqual(route["litellm_params"]["api_key"], "os.environ/AZURE_API_KEY")
        self.assertIn("Synced deployments", stderr.getvalue())

    def test_sync_reads_deployments_only_preserves_last_good_snapshot_and_reports_drift(
        self,
    ):
        self.seed()
        credentials = self.path.read_bytes()
        endpoint = "https://different-subdomain.openai.azure.com/openai/v1"
        details = account(subdomain="different-subdomain")
        deployment: dict[str, Any] = {
            "name": "astra",
            "properties": {
                "provisioningState": "Succeeded",
                "model": {
                    "name": "test-model",
                    "version": "2026-01-01",
                    "format": "OpenAI",
                },
                "capabilities": {"responses": "true"},
                "rateLimits": [
                    {"key": "token", "count": 123000.0, "renewalPeriod": 60.0}
                ],
            },
        }
        extra = {**deployment, "name": "extra"}

        with mock.patch.object(
            transport, "az", side_effect=[details, [deployment, extra]]
        ) as az:
            status, output = self.cli("sync-deployments")

        self.assertEqual(status, 0, output)
        self.assertEqual(
            [call.args[0][2:4] for call in az.call_args_list],
            [["show", "--name"], ["deployment", "list"]],
        )
        self.assertIn("123,000 TPM", output)
        self.assertIn("RPM not reported", output)
        self.assertIn("extra: test-model", output)
        self.assertNotIn(KEYS["key1"], output)

        path = foundry_deployments.snapshot_path(self.root, endpoint)
        snapshot = path.read_bytes()
        rows = json.loads(snapshot)["deployments"]

        self.assertEqual(set(rows), {"astra", "extra"})
        self.assertEqual(rows["astra"]["limits"], {"tpm": 123000})
        self.assertEqual(self.path.read_bytes(), credentials)

        # A failed sync leaves the last good snapshot in place.
        for failure in (
            foundry.FoundryError("permission denied"),
            {"unexpected": "shape"},
            [deployment, deployment],
        ):
            with (
                self.subTest(failure=failure),
                mock.patch.object(transport, "az", side_effect=[details, failure]),
            ):
                self.assertEqual(self.cli("sync-deployments")[0], 1)
                self.assertEqual(path.read_bytes(), snapshot)

        # Pausing one deployment and deleting another is reported as drift.
        deployment["properties"]["deploymentState"] = "Paused"

        with mock.patch.object(transport, "az", side_effect=[details, [deployment]]):
            status, output = self.cli("sync-deployments")

        self.assertEqual(status, 0, output)
        self.assertIn("astra: omitted (Azure deployment is paused)", output)
        self.assertIn("Changed since last sync: astra, extra", output)
        self.assertNotIn("extra", json.loads(path.read_bytes())["deployments"])

        # Resuming brings the route back.
        deployment["properties"]["deploymentState"] = "Running"

        with mock.patch.object(transport, "az", side_effect=[details, [deployment]]):
            status, output = self.cli("sync-deployments")

        self.assertEqual(status, 0, output)
        self.assertIn("astra: test-model", output)
        self.assertIn("Changed since last sync: astra", output)

    def test_invalid_ip_does_not_run_azure(self):
        with (
            mock.patch.object(transport, "az") as az,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = foundry.main(
                ["deploy", "--subscription", SUB, "--public-ip", "::1"]
            )

        self.assertEqual(result, 1)
        az.assert_not_called()

    def test_target_switch_and_credential_refresh_atomically_publish_matching_pair(
        self,
    ):
        self.seed()
        flags = [
            "--subscription",
            OTHER_SUB,
            "--resource-group",
            "other-rg",
            "--name",
            "second-account",
        ]
        details = account("second-account", OTHER_SUB, "other-rg", "custom-endpoint")
        alternate_keys = {"key1": "other-test-key-one", "key2": "other-test-key-two"}

        with mock.patch.object(
            transport, "az", side_effect=[details, alternate_keys]
        ) as az:
            status, output = self.cli("target", *flags)

        self.assertEqual(status, 0, output)
        self.assertEqual(
            self.saved(),
            {
                "target": {
                    "subscription": OTHER_SUB,
                    "resource_group": "other-rg",
                    "name": "second-account",
                },
                "endpoint": "https://custom-endpoint.openai.azure.com",
                "api_key": alternate_keys["key1"],
            },
        )
        self.assertEqual(
            [call.args[1] for call in az.call_args_list], [OTHER_SUB, OTHER_SUB]
        )
        self.assertEqual(
            self.cli("target"), (0, f"{OTHER_SUB}/other-rg/second-account\n")
        )

        with mock.patch.object(
            transport, "az", side_effect=[details, alternate_keys]
        ) as az:
            status, output = self.cli("credentials", "--slot", "key2")

        self.assertEqual(status, 0, output)
        self.assertEqual(self.saved()["api_key"], alternate_keys["key2"])
        self.assertEqual(
            [call.args[0][2:4] for call in az.call_args_list],
            [["show", "--name"], ["keys", "list"]],
        )
        self.assertNotIn(alternate_keys["key2"], output)

    def test_failed_target_switch_keeps_selection_and_key(self):
        self.seed()
        old = self.path.read_bytes()

        with (
            mock.patch.object(
                transport, "az", side_effect=[account("other-account"), KEYS]
            ),
            mock.patch.object(
                foundry_keys, "atomic_write", side_effect=OSError("test-private-error")
            ),
        ):
            self.path.with_name("foundry.lock").write_text("\n", encoding="utf-8")
            status, output = self.cli("target", "--name", "other-account")

        self.assertEqual(status, 1)
        self.assertNotIn("test-private-error", output)
        self.assertEqual(self.path.read_bytes(), old)

    def test_deploy_refuses_implicit_saved_target_or_cross_scope(self):
        self.seed()

        with mock.patch.object(transport, "az") as az:
            for flags in (
                [],
                ["--allow-existing-account"],
                ["--resource-group", "elsewhere"],
                ["--subscription", OTHER_SUB, "--name", "other-account"],
            ):
                status, output = self.cli(
                    "deploy", *flags, "--public-ip", "203.0.113.4"
                )

                self.assertEqual(status, 1)
                self.assertIn("--name", output)
                az.assert_not_called()

        self.assertEqual(self.saved()["api_key"], KEYS["key1"])

    def test_explicit_existing_account_requires_acknowledgement_before_writes(self):
        flags = (*ACCOUNT, "--public-ip", "203.0.113.4")

        with mock.patch.object(
            transport, "az", side_effect=[True, [account()["id"].upper()]]
        ) as az:
            status, output = self.cli("deploy", *flags)

            self.assertEqual(status, 1)
            self.assertIn("--allow-existing-account", output)
            self.assertIn("replaces its IP allow-list", output)
            self.assertEqual(
                [call.args[0][:2] for call in az.call_args_list],
                [["group", "exists"], ["resource", "list"]],
            )

        with mock.patch.object(
            transport, "az", side_effect=[True, [account()["id"]], None]
        ) as az:
            status, output = self.cli("deploy", *flags, "--allow-existing-account")

            self.assertEqual(status, 0, output)
            self.assertEqual(
                az.call_args.args[0][:3], ["deployment", "group", "create"]
            )
            self.assertIn("foundryName=my-foundry", az.call_args.args[0])

    def test_key_slot_matching_accepts_equivalent_https_endpoint(self):
        target = foundry_account.Target(SUB, "rg", "my-foundry")
        endpoint = "https://my-foundry.openai.azure.com"
        data = {
            "endpoint": "https://MY-FOUNDRY.openai.azure.com:443/openai/v1/",
            "api_key": KEYS["key2"],
        }

        self.assertEqual(foundry_keys.local_slot(data, target, endpoint, KEYS), "key2")

        data["endpoint"] = endpoint + ":8443"

        self.assertIsNone(foundry_keys.local_slot(data, target, endpoint, KEYS))

    def test_rotation_changes_one_slot_and_stages_alternate_only_when_needed(self):
        for active in KEYS:
            with self.subTest(active=active):
                self.seed(slot=active)
                updated = dict(KEYS, key1="test-replacement")

                def fake_az(arguments, subscription, output, updated=updated):
                    if arguments[2] == "show":
                        return account()

                    if arguments[3] == "regenerate":
                        self.assertEqual(arguments[-2:], ["--key-name", "Key1"])
                        self.assertEqual(output, "none")
                        self.assertEqual(self.saved()["api_key"], KEYS["key2"])

                        return None

                    return updated if az.call_count == 4 else KEYS

                with mock.patch.object(transport, "az", side_effect=fake_az) as az:
                    status, output = self.cli("rotate-key", "--slot", "key1", "--yes")

                self.assertEqual(status, 0, output)
                self.assertEqual(self.saved()["api_key"], updated["key1"])
                self.assertEqual(az.call_count, 4)
                self.assertEqual("Saved key2 locally" in output, active == "key1")

                for key in (*KEYS.values(), updated["key1"]):
                    self.assertNotIn(key, output + repr(az.call_args_list))

    def test_rotation_acknowledgment_and_preflight_write_failure_prevent_regeneration(
        self,
    ):
        self.seed()
        self.path.with_name("foundry.lock").write_text("\n", encoding="utf-8")

        for flags in ([], ["--yes"]):
            with (
                mock.patch.object(transport, "az", side_effect=[account(), KEYS]) as az,
                mock.patch.object(
                    foundry_keys, "atomic_write", side_effect=OSError("private error")
                ) as save,
            ):
                status, output = self.cli("rotate-key", "--slot", "key1", *flags)

            self.assertEqual(status, 1)
            self.assertEqual(az.call_count, 2)
            self.assertEqual(save.call_count, bool(flags))
            self.assertNotIn("private error", output)
            self.assertEqual(self.saved()["api_key"], KEYS["key1"])

    def test_rotation_final_write_failure_leaves_other_key_and_refresh_recovers(self):
        self.seed()
        self.path.with_name("foundry.lock").write_text("\n", encoding="utf-8")
        updated = dict(KEYS, key1="test-replacement")
        write = foundry_keys.atomic_write

        def fail_final(path, text, updated=updated):
            if json.loads(text)["api_key"] == updated["key1"]:
                raise OSError("test-secret-write-error")

            write(path, text)

        with (
            mock.patch.object(
                transport, "az", side_effect=[account(), KEYS, None, updated]
            ),
            mock.patch.object(foundry_keys, "atomic_write", side_effect=fail_final),
        ):
            status, output = self.cli("rotate-key", "--slot", "key1", "--yes")

        self.assertEqual(status, 1)
        self.assertIn("foundry credentials", output)
        self.assertNotIn("test-secret-write-error", output)
        self.assertEqual(self.saved()["api_key"], updated["key2"])

        with mock.patch.object(transport, "az", side_effect=[account(), updated]):
            status, output = self.cli("credentials", "--slot", "key1")

        self.assertEqual(status, 0, output)
        self.assertEqual(self.saved()["api_key"], updated["key1"])

    def test_ambiguous_regeneration_failure_does_not_retry_or_discard_standby(self):
        self.seed(slot="key2")

        with mock.patch.object(
            transport,
            "az",
            side_effect=[account(), KEYS, foundry.FoundryError("test-private-error")],
        ) as az:
            status, output = self.cli("rotate-key", "--slot", "key2", "--yes")

        self.assertEqual(status, 1)
        self.assertEqual(az.call_count, 3)
        self.assertEqual(az.call_args.args[0][-2:], ["--key-name", "Key2"])
        self.assertIn("Azure may have changed it", output)
        self.assertNotIn("test-private-error", output)
        self.assertEqual(self.saved()["api_key"], KEYS["key1"])

    def test_concurrent_credential_command_cannot_enter_rotation(self):
        self.seed()

        with foundry_keys.credential_update(), mock.patch.object(transport, "az") as az:
            status, output = self.cli("rotate-key", "--slot", "key1", "--yes")

        self.assertEqual(status, 1)
        self.assertIn("Another operation", output)
        az.assert_not_called()

    def test_rotation_refuses_cross_account_and_refresh_migrates_legacy_slot(self):
        legacy = self.path.with_name("foundry.env.sh")
        legacy.write_text(
            "export AZURE_OPENAI_BASE_URL='https://my-foundry.openai.azure.com/openai/v1'\n"
            f"export AZURE_OPENAI_API_KEY='{KEYS['key2']}'\n",
            encoding="utf-8",
        )

        with mock.patch.object(
            transport, "az", side_effect=[account("other-account"), KEYS]
        ) as az:
            flags = [*ACCOUNT[:-1], "other-account"]
            status, output = self.cli("rotate-key", *flags, "--slot", "key1", "--yes")

        self.assertEqual(status, 1)
        self.assertIn("Cannot match", output)
        self.assertFalse(self.path.exists())
        self.assertEqual(az.call_count, 2)

        with mock.patch.object(transport, "az", side_effect=[account(), KEYS]):
            status, output = self.cli("credentials", *ACCOUNT)

        self.assertEqual(status, 0, output)
        self.assertEqual(self.saved()["api_key"], KEYS["key2"])
        self.assertTrue(legacy.exists())

    def test_azure_errors_never_echo_key_or_stderr(self):
        result = subprocess.CompletedProcess([], 1, "secret-key", "secret-key")

        with (
            mock.patch.object(transport.shutil, "which", return_value="az"),
            mock.patch.object(transport.subprocess, "run", return_value=result),
        ):
            for action in (["show"], ["keys", "list"], ["keys", "regenerate"]):
                with (
                    self.subTest(action=action),
                    self.assertRaises(foundry.FoundryError) as error,
                ):
                    transport.az(["cognitiveservices", "account", *action], SUB)

                self.assertNotIn("secret-key", str(error.exception))

    def test_deploy_and_quota_errors_show_operation_and_stderr(self):
        failure = subprocess.CompletedProcess([], 1, "", "quota unavailable")

        with (
            mock.patch.object(transport.shutil, "which", return_value="az"),
            mock.patch.object(transport.subprocess, "run", return_value=failure),
        ):
            for command in (
                ["group", "create", "--name", "rg"],
                ["cognitiveservices", "usage", "list", "--location", "east"],
            ):
                with (
                    self.subTest(command=command),
                    self.assertRaises(foundry.FoundryError) as error,
                ):
                    transport.az(command, "sub")

                self.assertIn("quota unavailable", str(error.exception))
                self.assertIn(
                    " ".join(
                        command[
                            : command.index("--name")
                            if "--name" in command
                            else command.index("--location")
                        ]
                    ),
                    str(error.exception),
                )

    def test_quota_filters_units_json_and_partial_failure(self):
        meters = [
            meter(
                "OpenAI.GlobalStandard.model-a",
                "Tokens per minute (thousands)",
                limit=10,
                used=2,
            ),
            meter(
                "OpenAI.GlobalStandard.model-b",
                "Requests per minute",
                limit=5,
                used=1,
            ),
            meter("OpenAI.GlobalStandard.model-a", "Tokens per minute"),
        ]

        def fake_az(arguments, subscription, output="json"):
            self.assertEqual(subscription, "sub")

            if arguments[-1] == "west":
                raise foundry.FoundryError("failure")

            return meters

        stdout, stderr = io.StringIO(), io.StringIO()

        with (
            mock.patch.object(transport, "az", side_effect=fake_az),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            status = foundry.main(
                [
                    "quotas",
                    "--subscription",
                    "sub",
                    "--region",
                    "west",
                    "--region",
                    "east",
                    "--model",
                    "MODEL-A",
                    "--deployment-type",
                    "globalstandard",
                    "--json",
                ]
            )

        self.assertEqual(status, 0)
        self.assertIn("west", stderr.getvalue())
        self.assertIn("failure", stderr.getvalue())
        self.assertEqual(
            json.loads(stdout.getvalue()),
            [
                {
                    "Region": "east",
                    "Model": "model-a",
                    "DeploymentType": "GlobalStandard",
                    "Unit": "TPM",
                    "Limit": 10000,
                    "Allocated": 2000,
                    "Free": 8000,
                }
            ],
        )

    def test_discovery_and_include_zero(self):
        provider = {
            "resourceTypes": [
                {"resourceType": "locations/usages", "locations": ["East US"]}
            ]
        }
        locations = [
            {
                "name": "eastus",
                "displayName": "East US",
                "metadata": {"regionType": "Physical"},
            }
        ]
        usage = [
            meter("OpenAI.FineTuned.model", "Deployments"),
            meter("CognitiveServices.Accounts", limit=1),
        ]
        stdout = io.StringIO()

        with (
            mock.patch.object(
                transport, "az", side_effect=[provider, locations, usage]
            ),
            contextlib.redirect_stdout(stdout),
        ):
            status = foundry.main(
                ["quotas", "--subscription", "sub", "--include-zero", "--json"]
            )

        self.assertEqual(status, 0)
        self.assertEqual(
            [row["Model"] for row in json.loads(stdout.getvalue())], ["(shared)"]
        )

    def test_azure_json_call_uses_explicit_subscription_and_never_logs_output(self):
        response = subprocess.CompletedProcess([], 0, '"key-value"', "")

        with (
            mock.patch.object(transport.shutil, "which", return_value="az"),
            mock.patch.object(
                transport.subprocess, "run", return_value=response
            ) as run,
        ):
            self.assertEqual(
                transport.az(["keys", "list"], "subscription"), "key-value"
            )

        command = run.call_args.args[0]

        self.assertEqual(command[1:3], ["keys", "list"])
        self.assertEqual(command[command.index("--subscription") + 1], "subscription")
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.PIPE)

    def test_windows_az_cmd_is_quoted_and_rejects_expansion(self):
        response = subprocess.CompletedProcess([], 0, "[]", "")

        with (
            mock.patch.object(transport.os, "name", "nt"),
            mock.patch.object(
                transport.shutil, "which", return_value=r"C:\Azure CLI\az.cmd"
            ),
            mock.patch.object(
                transport.subprocess, "run", return_value=response
            ) as run,
        ):
            self.assertEqual(transport.az(["account", "list-locations"], "sub"), [])
            self.assertIn('"C:\\Azure CLI\\az.cmd"', run.call_args.args[0])

            with self.assertRaises(foundry.FoundryError):
                transport.az(["account", "list-locations"], "%INJECTION%")

            self.assertEqual(run.call_count, 1)

    @unittest.skipUnless(os.name == "nt", "Windows cmd.exe test")
    def test_windows_az_cmd_executes_with_spaced_arguments(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            script = Path(directory) / "foundry test dummy.cmd"
            script.write_text(
                '@echo off\r\necho ["%~1","%~2","%~3"]\r\n', encoding="utf-8"
            )

            with mock.patch.object(transport.shutil, "which", return_value=str(script)):
                self.assertEqual(
                    transport.az(
                        ["first & argument", "second argument", "third"], "sub"
                    ),
                    ["first & argument", "second argument", "third"],
                )

    def test_private_writer_real_replace_and_exclusive_create(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            output = Path(directory) / "private" / "output"
            private_files.atomic_write(output, "first \u2603", replace=False)

            self.assertEqual(output.read_text(encoding="utf-8"), "first \u2603")

            if os.name != "nt":
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)

            with self.assertRaises(FileExistsError):
                private_files.atomic_write(output, "lost", replace=False)

            self.assertEqual(output.read_text(encoding="utf-8"), "first \u2603")

            private_files.atomic_write(output, "replaced")

            self.assertEqual(output.read_text(encoding="utf-8"), "replaced")

    def test_private_writer_rejects_linked_parent(self):
        with (
            mock.patch.object(Path, "is_symlink", return_value=True),
            self.assertRaises(OSError),
        ):
            private_files.atomic_write(Path("refused"), "secret")

    def test_quota_meters_are_labelled_with_unit_and_scale(self):
        cases = [
            ("Enqueued tokens (thousands)", "Queued tokens", 1000),
            ("Tokens Per Minute (thousands)", "TPM", 1000),
            ("Tokens per minute (ten thousand)", "TPM", 10000),
            ("Requests Per Minute - 10,000", "RPM", 10000),
            ("Requests per minute (1,000)", "RPM", 1000),
            ("Provisioned throughput unit", "PTU", 1),
            ("Standard deployments", "Deployments", 1),
            ("Something else", "Quota units", 1),
        ]

        for label, unit, scale in cases:
            with self.subTest(label=label):
                name = {"value": "OpenAI.Standard.gpt-x", "localizedValue": label}
                quota = {"name": name, "limit": 5, "currentValue": 2}

                row = foundry_quotas.quota_row("eastus", quota)

                expected = {
                    "Region": "eastus",
                    "Model": "gpt-x",
                    "DeploymentType": "Standard",
                    "Unit": unit,
                    "Limit": 5 * scale,
                    "Allocated": 2 * scale,
                    "Free": 3 * scale,
                }

                self.assertEqual(row, expected)

    def test_quota_meters_without_a_single_model_are_shared(self):
        cases = [
            ("OpenAI.Standard", "Standard"),
            ("OpenAI.FineTuned.gpt-x", "FineTuned"),
            ("", ""),
        ]

        for value, kind in cases:
            with self.subTest(value=value):
                row = foundry_quotas.quota_row("eastus", {"name": {"value": value}})

                self.assertEqual(
                    (row["Model"], row["DeploymentType"]), ("(shared)", kind)
                )


def azure_failure(stderr):
    """The exception az raises when Azure CLI exits with an error and ``stderr``."""
    failure = subprocess.CompletedProcess([], 1, "", stderr)

    with (
        mock.patch.object(transport.shutil, "which", return_value="az"),
        mock.patch.object(transport.subprocess, "run", return_value=failure),
    ):
        try:
            transport.az(["deployment", "group", "create", "--name", "x"], SUB, "none")
        except transport.AzureError as error:
            return error

    raise AssertionError("az did not fail")


def codes(stderr):
    return [entry.code for entry in transport.error_entries(stderr)]


NESTED_JSON = (
    'ERROR: Deployment failed. Correlation ID: req-secret-123. {"status": "Failed", '
    '"error": {"code": "ResourceDeploymentFailure", "message": "wrapper", '
    '"details": [{"code": "InsufficientQuota", "message": "needs 50 units for '
    'deployment of key=SECRET-KEY"}]}}'
)
NESTED_TEXT = (
    "ERROR: (DeploymentFailed) At least one resource deployment operation failed.\n"
    "Code: DeploymentFailed\n"
    "Message: At least one resource deployment operation failed.\n"
    "Exception Details:\t(InsufficientQuota) This operation requires 50 capacity "
    "for SECRET-KEY.\n"
    "\tCode: InsufficientQuota\n"
    "\tMessage: This operation requires 50 capacity for SECRET-KEY.\n"
)


class ErrorEntryTests(unittest.TestCase):
    def test_nested_json_yields_wrapper_then_cause(self):
        self.assertEqual(
            codes(NESTED_JSON), ["ResourceDeploymentFailure", "InsufficientQuota"]
        )

    def test_az_text_form_yields_wrapper_then_cause_once_each(self):
        self.assertEqual(codes(NESTED_TEXT), ["DeploymentFailed", "InsufficientQuota"])

        entries = transport.error_entries(NESTED_TEXT)

        self.assertIn("50 capacity", entries[1].message)

    def test_a_bare_parenthesized_code_has_an_empty_message(self):
        entries = transport.error_entries("ERROR: (InsufficientQuota)\n")

        self.assertEqual(entries, (transport.ErrorEntry("InsufficientQuota", ""),))

    def test_text_that_mentions_a_code_is_not_a_code(self):
        for stderr in (
            "The request hit (InsufficientQuota) in the middle of a sentence.",
            "See Code: InsufficientQuota in the documentation for details",
            "quota exceeded for this subscription",
            "",
        ):
            with self.subTest(stderr=stderr):
                self.assertEqual(codes(stderr), [])

    def test_json_codes_win_over_text_lines(self):
        stderr = '(InsufficientQuota) not trusted\n{"error": {"code": "BadRequest"}}'

        self.assertEqual(codes(stderr), ["BadRequest"])

    def test_json_message_text_is_never_parsed_for_codes(self):
        stderr = json.dumps(
            {
                "error": {
                    "code": "BadRequest",
                    "message": "quota\nCode: InsufficientQuota\n(QuotaExceeded) x",
                }
            }
        )

        self.assertEqual(codes(stderr), ["BadRequest"])

    def test_nesting_depth_and_size_are_bounded(self):
        node: dict[str, Any] = {"code": "Innermost"}
        for level in range(200):
            node = {"code": f"Level{level}", "details": [node]}

        found = codes(json.dumps({"error": node}))

        self.assertLessEqual(len(found), transport.MAX_ERROR_DEPTH)
        self.assertNotIn("Innermost", found)
        self.assertEqual(
            codes('{"code": "Late"} ' + "x" * 70000 + '{"code": "Z"}'), ["Late"]
        )

    def test_malformed_output_gives_no_codes(self):
        for stderr in ('{"code": ', '{"code": 7}', "{{{", '{"code": "bad code"}'):
            with self.subTest(stderr=stderr):
                self.assertEqual(codes(stderr), [])

    def test_the_original_message_and_exception_type_are_kept(self):
        error = azure_failure(NESTED_JSON)

        self.assertIsInstance(error, transport.FoundryError)
        self.assertIn("az deployment group create failed", str(error))
        self.assertIn("InsufficientQuota", str(error))


class DiagnosticsTests(unittest.TestCase):
    def deploy(self, stderr, *extra):
        """Run a deploy whose ARM submission fails with ``stderr``.

        Each run gets its own root, because a failed deployment leaves a
        journal that the next run on the same root would first try to settle.
        """
        directory = self.enterContext(
            tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="tmp-foundry-")
        )
        self.enterContext(mock.patch.object(foundry_account, "ROOT", Path(directory)))
        foundry_account.credentials_path().parent.mkdir()

        failure = azure_failure(stderr)
        calls = []

        def azure(command, subscription, output="json"):
            calls.append(command[:2])
            if command[:2] == ["group", "exists"]:
                return False
            if command[:2] == ["group", "create"]:
                return None
            raise failure

        output = io.StringIO()
        flags = ["deploy", *ACCOUNT, "--public-ip", "203.0.113.4", *extra]

        with (
            mock.patch.object(transport, "az", side_effect=azure),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            status = foundry.main(flags)

        self.assertEqual(calls[-1], ["deployment", "group"])
        return status, output.getvalue()

    def assert_redacted(self, output):
        for secret in ("SECRET-KEY", "req-secret-123", "needs 50 units", "wrapper"):
            self.assertNotIn(secret, output)
        self.assertNotIn("https://", output)
        self.assertNotIn("{", output)

    def test_nested_quota_failure_gets_quota_advice_without_raw_output(self):
        for stderr in (NESTED_JSON, NESTED_TEXT):
            with self.subTest(stderr=stderr[:20]):
                status, output = self.deploy(stderr, "--location", "westeurope")

                self.assertEqual(status, 1)
                self.assertIn("Deployment failed", output)
                self.assertIn("InsufficientQuota (quota exhausted)", output)
                self.assertIn("Management center > Quota for westeurope", output)
                self.assertIn("rerun the same deploy command", output)
                self.assert_redacted(output)

    def test_unavailable_model_or_sku_suggests_another_region_or_model(self):
        for code in ("SkuNotAvailable", "DeploymentModelNotSupported"):
            with self.subTest(code=code):
                stderr = json.dumps({"error": {"code": code, "message": "secret"}})

                status, output = self.deploy(stderr)

                self.assertEqual(status, 1)
                self.assertIn(f"{code} (model or capacity not available here)", output)
                self.assertIn("another region with --location", output)
                self.assertNotIn("secret", output)

    def test_capacity_constraint_failure_suggests_valid_sizing(self):
        stderr = json.dumps(
            {
                "error": {
                    "code": "InvalidTemplateDeployment",
                    "details": [
                        {
                            "code": "InvalidResourceProperties",
                            "message": "The specified Capacity '7' is not valid",
                        }
                    ],
                }
            }
        )

        status, output = self.deploy(stderr, "--capacity", "7")

        self.assertEqual(status, 1)
        self.assertIn("InvalidResourceProperties (capacity not allowed)", output)
        self.assertIn("--max-quota picks the largest valid capacity", output)
        self.assertNotIn("'7'", output)

    def test_every_distinct_cause_is_reported_once(self):
        stderr = json.dumps(
            {
                "error": {
                    "code": "DeploymentFailed",
                    "details": [
                        {"code": "InsufficientQuota"},
                        {"code": "QuotaExceeded"},
                        {"code": "SkuNotAvailable"},
                    ],
                }
            }
        )

        status, output = self.deploy(stderr)

        self.assertEqual(status, 1)
        self.assertIn("InsufficientQuota (quota exhausted)", output)
        self.assertIn("QuotaExceeded (quota exhausted)", output)
        self.assertIn("SkuNotAvailable (model or capacity", output)
        self.assertEqual(output.count("Management center > Quota"), 1)
        self.assertEqual(output.count("another region with --location"), 1)

    def test_misleading_text_without_a_matching_code_stays_unknown(self):
        cases = (
            '{"error": {"code": "BadRequest", "message": "InsufficientQuota quota '
            'exceeded, capacity must be a multiple of 10"}}',
            '{"error": {"code": "InvalidResourceProperties", "message": "The '
            'quota tag is not valid"}}',
            "ERROR: The quota for this deployment is exceeded (InsufficientQuota).",
            "ERROR: model not available in this region, capacity unavailable",
        )

        for stderr in cases:
            with self.subTest(stderr=stderr[:40]):
                status, output = self.deploy(stderr)

                self.assertEqual(status, 1)
                self.assertIn("Azure CLI operation az deployment group create", output)
                self.assertNotIn("Deployment failed: Azure reported", output)
                self.assertNotIn("Management center", output)

    def test_unknown_failures_keep_the_existing_message(self):
        status, output = self.deploy("something odd happened")

        self.assertEqual(status, 1)
        self.assertEqual(
            output.strip(),
            "Error: Azure CLI operation az deployment group create failed: "
            "something odd happened",
        )

    def test_a_code_wins_over_conflicting_text(self):
        stderr = json.dumps(
            {
                "error": {
                    "code": "InsufficientQuota",
                    "message": "capacity must be a multiple of 10; model not "
                    "available in this region",
                }
            }
        )

        _status, output = self.deploy(stderr)

        self.assertIn("InsufficientQuota (quota exhausted)", output)
        self.assertNotIn("capacity not allowed", output)
        self.assertNotIn("another region with --location", output)


class PreflightDiagnosticsTests(unittest.TestCase):
    """--max-quota failures, using the MaxQuotaAzure fake from this module."""

    @override
    def setUp(self):
        manifest = Path(__file__).resolve().parents[1] / "foundry-models.json"
        directory = self.enterContext(
            tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="tmp-foundry-")
        )
        self.root = Path(directory)
        (self.root / manifest.name).write_bytes(manifest.read_bytes())
        self.azure = MaxQuotaAzure(json.loads(manifest.read_bytes()))

    def failure(self, azure=None):
        with self.assertRaises(foundry_capacity.FoundryError) as error:
            foundry_capacity.maximum_capacities(
                azure or self.azure, self.root, SUB, "francecentral"
            )
        return str(error.exception)

    def test_exhausted_quota_names_the_models_and_suggests_a_quota_change(self):
        self.azure.meters[1]["currentValue"] = 150

        message = self.failure()

        self.assertIn("astra", message)
        self.assertIn("no unallocated quota", message)
        self.assertIn("What to do:", message)
        self.assertIn("Management center > Quota for francecentral", message)
        self.assertNotIn("another region", message)

    def test_missing_regional_capacity_suggests_another_region_or_model(self):
        key = list(self.azure._regional)[1]
        identity, _ = self.azure._regional[key]
        self.azure._regional[key] = (identity, 0)

        message = self.failure()

        self.assertIn("no Azure-reported regional capacity", message)
        self.assertIn("another region with --location", message)
        self.assertNotIn("Management center", message)

    def test_unlisted_model_suggests_another_region_or_model(self):
        self.azure.catalog.pop()

        message = self.failure()

        self.assertIn("is not listed for GlobalStandard", message)
        self.assertIn("another region with --location", message)

    def test_disallowed_sizes_suggest_valid_sizing(self):
        # astra only accepts 25, 50 or 100 units; only 20 are free.
        self.azure.meters[1]["currentValue"] = 130

        message = self.failure()

        self.assertIn("astra", message)
        self.assertIn("no valid capacity fits", message)
        self.assertIn("--max-quota picks the largest valid capacity", message)

    def test_missing_quota_meter_is_reported_as_missing_data(self):
        self.azure.meters.pop(0)

        message = self.failure()

        self.assertIn("is missing, ambiguous, or blocked", message)
        self.assertIn("signed in with access to the subscription", message)

    def test_azure_failure_with_a_known_code_hides_raw_output(self):
        def azure(command, subscription, output="json"):
            if command[:3] == ["rest", "--method", "get"]:
                raise azure_failure(NESTED_JSON)
            return self.azure(command, subscription, output)

        message = self.failure(azure)

        self.assertIn("Azure reported InsufficientQuota (quota exhausted)", message)
        self.assertIn("Management center > Quota", message)
        self.assertNotIn("SECRET-KEY", message)
        self.assertNotIn("req-secret-123", message)

    def test_azure_failure_without_a_known_code_keeps_the_existing_text(self):
        def azure(command, subscription, output="json"):
            if command[:3] == ["rest", "--method", "get"]:
                raise azure_failure("plain failure")
            return self.azure(command, subscription, output)

        message = self.failure(azure)

        self.assertIn("az deployment group create failed: plain failure", message)
        self.assertNotIn("What to do", message)


if __name__ == "__main__":
    unittest.main()
