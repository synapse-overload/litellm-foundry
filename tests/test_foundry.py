import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


from scripts import foundry, private_files


class FoundryTests(unittest.TestCase):
    def test_deploy_targets_subscription_and_passes_template_parameters(self):
        with mock.patch.object(foundry, "az") as az, contextlib.redirect_stdout(io.StringIO()):
            result = foundry.main(["deploy", "--subscription", "sub", "--name", "my-foundry",
                                   "--public-ip", "203.0.113.4", "--capacity", "12"])
        self.assertEqual(result, 0)
        self.assertEqual(az.call_count, 2)
        self.assertTrue(all(call.args[1] == "sub" for call in az.call_args_list))
        deployment = az.call_args_list[1].args[0]
        self.assertIn("foundryName=my-foundry", deployment)
        self.assertIn("allowedPublicIp=203.0.113.4", deployment)
        self.assertIn("modelCapacity=12", deployment)
        self.assertNotIn("set", deployment)

    def test_invalid_ip_does_not_run_azure(self):
        with mock.patch.object(foundry, "az") as az, contextlib.redirect_stderr(io.StringIO()):
            result = foundry.main(["deploy", "--subscription", "sub", "--public-ip", "::1"])
        self.assertEqual(result, 1)
        az.assert_not_called()

    def test_credentials_only_pass_key_to_private_writer(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(foundry, "az", return_value="secret-key") as az,
              mock.patch.object(foundry, "atomic_write") as save,
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            result = foundry.main(["credentials", "--subscription", "sub", "--name", "my-foundry"])
        self.assertEqual(result, 0)
        self.assertEqual(az.call_args.args[1], "sub")
        self.assertEqual(json.loads(save.call_args.args[1]),
                         {"endpoint": "https://my-foundry.openai.azure.com", "api_key": "secret-key"})
        self.assertNotIn("secret-key", stdout.getvalue() + stderr.getvalue())

    def test_azure_errors_never_echo_key_or_stderr(self):
        result = subprocess.CompletedProcess([], 1, "secret-key", "secret-key")
        with (mock.patch.object(foundry.shutil, "which", return_value="az"),
              mock.patch.object(foundry.subprocess, "run", return_value=result),
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            status = foundry.main(["credentials", "--subscription", "sub", "--name", "my-foundry"])
        self.assertEqual(status, 1)
        self.assertNotIn("secret-key", stderr.getvalue())

    def test_deploy_and_quota_errors_show_operation_and_stderr(self):
        failure = subprocess.CompletedProcess([], 1, "", "quota unavailable")
        with (mock.patch.object(foundry.shutil, "which", return_value="az"),
              mock.patch.object(foundry.subprocess, "run", return_value=failure)):
            for command in (["group", "create", "--name", "rg"],
                            ["cognitiveservices", "usage", "list", "--location", "east"]):
                with self.subTest(command=command), self.assertRaises(foundry.FoundryError) as error:
                    foundry.az(command, "sub")
                self.assertIn("quota unavailable", str(error.exception))
                self.assertIn(" ".join(command[:command.index("--name") if "--name" in command
                                               else command.index("--location")]), str(error.exception))

    def test_quota_filters_units_json_and_partial_failure(self):
        meters = [
            {"name": {"value": "OpenAI.GlobalStandard.model-a",
                      "localizedValue": "Tokens per minute (thousands)"},
             "limit": 10, "currentValue": 2},
            {"name": {"value": "OpenAI.GlobalStandard.model-b",
                      "localizedValue": "Requests per minute"},
             "limit": 5, "currentValue": 1},
            {"name": {"value": "OpenAI.GlobalStandard.model-a",
                      "localizedValue": "Tokens per minute"},
             "limit": 0, "currentValue": 0},
        ]

        def fake_az(arguments, subscription, output="json"):
            self.assertEqual(subscription, "sub")
            if arguments[-1] == "west":
                raise foundry.FoundryError("failure")
            return meters

        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(foundry, "az", side_effect=fake_az),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            status = foundry.main(["quotas", "--subscription", "sub", "--region", "west",
                                   "--region", "east", "--model", "MODEL-A",
                                   "--deployment-type", "globalstandard", "--json"])
        self.assertEqual(status, 0)
        self.assertIn("west", stderr.getvalue())
        self.assertIn("failure", stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue()), [
            {"Region": "east", "Model": "model-a", "DeploymentType": "GlobalStandard",
             "Unit": "TPM", "Limit": 10000, "Allocated": 2000, "Free": 8000}])

    def test_discovery_and_include_zero(self):
        provider = {"resourceTypes": [{"resourceType": "locations/usages", "locations": ["East US"]}]}
        locations = [{"name": "eastus", "displayName": "East US",
                      "metadata": {"regionType": "Physical"}}]
        usage = [{"name": {"value": "OpenAI.FineTuned.model", "localizedValue": "Deployments"},
                  "limit": 0, "currentValue": 0},
                 {"name": {"value": "CognitiveServices.Accounts"}, "limit": 1, "currentValue": 0}]
        stdout = io.StringIO()
        with (mock.patch.object(foundry, "az", side_effect=[provider, locations, usage]),
              contextlib.redirect_stdout(stdout)):
            status = foundry.main(["quotas", "--subscription", "sub", "--include-zero", "--json"])
        self.assertEqual(status, 0)
        self.assertEqual([row["Model"] for row in json.loads(stdout.getvalue())], ["(shared)"])

    def test_azure_json_call_uses_explicit_subscription_and_never_logs_output(self):
        response = subprocess.CompletedProcess([], 0, '"key-value"', "")
        with (mock.patch.object(foundry.shutil, "which", return_value="az"),
              mock.patch.object(foundry.subprocess, "run", return_value=response) as run):
            self.assertEqual(foundry.az(["keys", "list"], "subscription"), "key-value")
        command = run.call_args.args[0]
        self.assertEqual(command[1:3], ["keys", "list"])
        self.assertEqual(command[command.index("--subscription") + 1], "subscription")
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.PIPE)

    def test_windows_az_cmd_is_quoted_and_rejects_expansion(self):
        response = subprocess.CompletedProcess([], 0, "[]", "")
        with (mock.patch.object(foundry.os, "name", "nt"),
              mock.patch.object(foundry.shutil, "which", return_value=r"C:\Azure CLI\az.cmd"),
              mock.patch.object(foundry.subprocess, "run", return_value=response) as run):
            self.assertEqual(foundry.az(["account", "list-locations"], "sub"), [])
            self.assertIn('"C:\\Azure CLI\\az.cmd"', run.call_args.args[0])
            with self.assertRaises(foundry.FoundryError):
                foundry.az(["account", "list-locations"], "%INJECTION%")
            self.assertEqual(run.call_count, 1)

    @unittest.skipUnless(os.name == "nt", "Windows cmd.exe test")
    def test_windows_az_cmd_executes_with_spaced_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "foundry test dummy.cmd"
            script.write_text('@echo off\r\necho ["%~1","%~2","%~3"]\r\n', encoding="utf-8")
            with mock.patch.object(foundry.shutil, "which", return_value=str(script)):
                self.assertEqual(foundry.az(["first & argument", "second argument", "third"], "sub"),
                                 ["first & argument", "second argument", "third"])

    def test_private_writer_real_replace_and_exclusive_create(self):
        with tempfile.TemporaryDirectory() as directory:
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
        with mock.patch.object(Path, "is_symlink", return_value=True):
            with self.assertRaises(OSError):
                private_files.atomic_write(Path("refused"), "secret")


if __name__ == "__main__":
    unittest.main()
