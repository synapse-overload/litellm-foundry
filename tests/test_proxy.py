import contextlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import proxy


class ProxyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.key = self.directory / "space & O'Brien %x%!" / "proxy.key"
        self.enterContext(patch.object(proxy, "PROXY_KEY", self.key))
        self.enterContext(patch.object(proxy, "SECRETS", self.directory))
        self.enterContext(contextlib.redirect_stdout(StringIO()))

    def test_register_preserves_other_providers_and_is_repeatable(self):
        path = self.directory / "providers.json"
        unrelated = {"provider": "another", "id": "astra", "name": "My Astra"}
        path.write_text(json.dumps({"models": [unrelated], "metadata": {"keep": True}}))
        proxy.configure(path, 4011)
        registered = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(registered["metadata"], {"keep": True})
        self.assertEqual(registered["models"][0], unrelated)
        self.assertEqual(registered["providers"][0]["baseUrl"], "http://127.0.0.1:4011/v1")
        self.assertEqual({m["wireModel"] for m in registered["models"][1:]},
                         {"astra", "sol", "terra", "luna"})
        self.assertFalse(self.key.exists())
        with patch.object(proxy, "atomic_write", side_effect=AssertionError("unnecessary write")):
            proxy.configure(path, 4011)

    def test_provider_conflict_and_invalid_json_leave_original_untouched(self):
        for original in ('{"providers":[{"name":"litellm","baseUrl":"elsewhere"}]}',
                         '{"models":[{"id":"astra","provider":"litellm","wireModel":"other"}]}',
                         '{', 'null'):
            with self.subTest(original=original):
                path = self.directory / "providers.json"
                path.write_bytes(original.encode())
                with self.assertRaises(ValueError):
                    proxy.configure(path, 4000)
                self.assertEqual(path.read_bytes(), original.encode())

    def test_existing_legacy_files_are_data_not_shell_programs(self):
        endpoint = "https://sample.openai.azure.com/openai/v1"
        ps = self.directory / "foundry.env.ps1"
        ps.write_text(f"$env:{proxy.BASE_VAR} = '{endpoint}'\n"
                      f"$env:{proxy.KEY_VAR} = 'test-secret'\nthrow 'do not execute'\n")
        sh = self.directory / "foundry.env.sh"
        sh.write_text(f"export {proxy.BASE_VAR}={endpoint}\n"
                      f"export {proxy.KEY_VAR}=test-secret\nexit 1\n")
        with patch.dict(os.environ, clear=True):
            self.assertEqual(proxy.azure_credentials(), (endpoint, "test-secret"))
            ps.unlink()
            self.assertEqual(proxy.azure_credentials(), (endpoint, "test-secret"))

    def test_credential_sources_are_never_mixed(self):
        path = self.directory / "foundry.json"
        path.write_text('{"endpoint":"https://first.example", "api_key":"private"}')
        with patch.dict(os.environ, {proxy.BASE_VAR: "https://second.example"}, clear=True):
            with self.assertRaises(ValueError):
                proxy.azure_credentials()
            self.assertEqual(proxy.azure_credentials(path),
                             ("https://first.example/openai/v1", "private"))
        path.write_text('{"endpoint":"http://outside.example", "api_key":"private"}')
        with self.assertRaises(ValueError):
            proxy.azure_credentials(path)

    def test_proxy_key_is_stable_and_resolves_from_another_cwd(self):
        token = proxy.proxy_key(self.key, create=True)
        self.assertEqual(proxy.proxy_key(self.key, create=True), token)
        self.assertEqual(subprocess.check_output(proxy.key_command(self.key), shell=True,
                                                 cwd=self.directory, text=True).strip(), token)
        self.key.write_text("unexpected")
        with self.assertRaises(ValueError):
            proxy.proxy_key(self.key, create=True)
        self.assertEqual(self.key.read_text(), "unexpected")

    def test_check_rejects_missing_models_and_non_catalog_responses(self):
        token = proxy.proxy_key(self.key, create=True)
        for payload, error in ((b'{"data":[{"id":"terra"}]}', "Missing proxy models"),
                               (b'{"data":null}', "invalid /v1/models")):
            with self.subTest(payload=payload), patch.object(proxy, "HTTPConnection") as connect:
                response = BytesIO(payload)
                response.status = 200
                connect.return_value.getresponse.return_value = response
                with self.assertRaisesRegex(ValueError, error):
                    proxy.check(4011)
                connect.return_value.request.assert_called_once_with(
                    "GET", "/v1/models", headers={"Authorization": f"Bearer {token}"})

    def test_start_passes_secrets_only_to_child_and_binds_loopback(self):
        with (patch.dict(os.environ, {proxy.BASE_VAR: "https://test.example",
                                      proxy.KEY_VAR: "fake-upstream"}, clear=True),
              patch.object(proxy.shutil, "which", return_value="litellm"),
              patch.object(proxy.subprocess, "run") as run):
            run.return_value.returncode = 17
            self.assertEqual(proxy.start(4012, None), 17)
            self.assertNotIn("LITELLM_MASTER_KEY", os.environ)
        args, kwargs = run.call_args
        self.assertEqual(args[0][-4:], ["--host", "127.0.0.1", "--port", "4012"])
        self.assertNotIn("fake-upstream", args[0])
        self.assertEqual(kwargs["env"]["AZURE_API_KEY"], "fake-upstream")
        self.assertEqual(kwargs["env"]["LITELLM_MASTER_KEY"], proxy.proxy_key(self.key))
