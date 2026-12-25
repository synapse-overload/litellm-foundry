import contextlib
from datetime import UTC, datetime, timedelta
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import tomllib
from typing import override
import unittest
from unittest.mock import Mock, patch

import yaml

from foundry_local_proxy import (
    foundry_account,
    foundry_deployments,
    foundry_proxy_server,
    paths,
    proxy,
    proxy_codex,
)
from foundry_local_proxy.foundry_azure import FoundryError
from foundry_local_proxy.foundry_models import pinned_models


def deployment(
    name, *, model="gpt-test", capabilities=None, rules=None, model_format="OpenAI"
):
    return {
        "name": name,
        "properties": {
            "provisioningState": "Succeeded",
            "model": {"name": model, "format": model_format},
            "capabilities": {"responses": True}
            if capabilities is None
            else capabilities,
            "rateLimits": rules,
        },
    }


class Reply(BytesIO):
    """A response body with the status attribute HTTPResponse has."""

    status = 200


def mixed_deployments():
    """Two usable routes among deployments that must each be left out."""
    paused = deployment("paused-route")
    paused["properties"]["deploymentState"] = "Paused"

    # Only the first rule is a deployment-wide per-minute limit.
    astra_rules = [
        {"key": "token", "count": 123000.0, "renewalPeriod": 60.0},
        {"key": "request", "count": 5.0, "renewalPeriod": 10.0},
        {
            "key": "request",
            "count": 10.0,
            "renewalPeriod": 60.0,
            "matchPatterns": [{"path": "embeddings"}],
        },
        {"key": "unrecognized", "count": 9, "renewalPeriod": 60},
    ]

    return [
        paused,
        deployment("astra", model="updated-astra", rules=astra_rules),
        deployment(
            "Second-Astra",
            model="updated-astra",
            capabilities={"responses": "true"},
        ),
        deployment("embeddings", capabilities={"embeddings": "true"}),
        deployment("third-party", model="vendor/model", model_format="Other"),
        {"name": "terra", "properties": {"provisioningState": "Failed"}},
    ]


def worker(status=0):
    """Stand in for a proxy process that has exited."""
    process = Mock()
    process.poll.return_value = process.wait.return_value = status
    return process


class ConfiguredLocationTests(unittest.TestCase):
    def test_start_uses_the_given_directories_and_passes_them_on(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        for name in (proxy.BASE_VAR, proxy.KEY_VAR):
            os.environ.pop(name, None)

        state, runtime = root / "state", root / "runtime"
        endpoint = "https://test.example/openai/v1"
        credentials = state / ".secrets" / "foundry.json"
        credentials.parent.mkdir(parents=True)
        credentials.write_text(
            json.dumps({"endpoint": endpoint, "api_key": "test"}), encoding="utf-8"
        )
        foundry_deployments.save_snapshot(
            state,
            endpoint,
            "account",
            foundry_deployments.normalize_deployments([deployment("astra")]),
        )

        def serve(command, *, env, **_):
            config = Path(command[command.index("--config") + 1])
            self.assertTrue(config.is_file())
            self.assertEqual(config.parent.parent, runtime)
            self.assertEqual(env[paths.STATE_VARIABLE], str(state))
            self.assertEqual(env[paths.RUNTIME_VARIABLE], str(runtime))
            return worker()

        arguments = ["--state-dir", str(state), "--runtime-dir", str(runtime)]
        with patch.object(proxy.subprocess, "Popen", side_effect=serve) as run:
            self.assertEqual(proxy.main(["start", *arguments]), 0)

        run.assert_called_once()
        self.assertTrue((state / ".secrets" / "proxy.key").is_file())
        self.assertEqual(list(runtime.iterdir()), [])


class ProxyTests(unittest.TestCase):
    @override
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.key = self.directory / "space & O'Brien %x%!" / "proxy.key"
        self.enterContext(
            patch.object(proxy, "default_key_path", return_value=self.key)
        )
        self.enterContext(patch.object(paths, "secrets", return_value=self.directory))
        self.enterContext(
            patch.object(paths, "state_root", return_value=self.directory)
        )
        self.enterContext(contextlib.redirect_stdout(StringIO()))
        self.stderr = self.enterContext(contextlib.redirect_stderr(StringIO()))
        self.enterContext(patch.dict(os.environ, clear=False))
        os.environ.pop(proxy.BASE_VAR, None)
        os.environ.pop(proxy.KEY_VAR, None)

    def seed_catalog(self, *items, endpoint="https://test.example/openai/v1"):
        credentials = self.directory / "foundry.json"
        credentials.write_text(
            json.dumps({"endpoint": endpoint, "api_key": "test"}), encoding="utf-8"
        )
        foundry_deployments.save_snapshot(
            self.directory,
            endpoint,
            "account",
            foundry_deployments.normalize_deployments(list(items)),
        )
        return credentials

    def test_register_preserves_other_providers_and_is_repeatable(self):
        self.seed_catalog(deployment("astra"), deployment("new-route"))
        path = self.directory / "providers.json"
        unrelated = {"provider": "another", "id": "astra", "name": "My Astra"}
        existing = {
            "provider": "litellm",
            "id": "astra",
            "wireModel": "astra",
            "modelId": "gpt-test",
            "name": "gpt-test (Foundry)",
        }
        path.write_text(
            json.dumps({"models": [unrelated, existing], "metadata": {"keep": True}})
        )
        proxy.configure(path, 4011)
        registered = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(registered["metadata"], {"keep": True})
        self.assertEqual(registered["models"][:2], [unrelated, existing])
        self.assertEqual(
            registered["providers"][0]["baseUrl"], "http://127.0.0.1:4011/v1"
        )
        self.assertEqual(registered["models"][2]["wireModel"], "new-route")
        self.assertIn("new-route", registered["models"][2]["name"])
        self.assertFalse(self.key.exists())

        with patch.object(
            proxy, "atomic_write", side_effect=AssertionError("unnecessary write")
        ):
            proxy.configure(path, 4011)

    def test_provider_models_advertise_known_responses_capabilities(self):
        provider, models = proxy.provider_entries(
            proxy.base_url(4000),
            proxy.key_argv(self.key),
            {
                "sol": "gpt-6.2-sol",
                "terra": "GPT-6.1-Terra",  # Azure's spelling may differ in case.
                "other": "gpt-test",
            },
        )

        self.assertEqual(provider["wireApi"], "responses")

        for model in models[:2]:
            self.assertEqual(model["maxPromptTokens"], 922000)
            self.assertEqual(model["maxOutputTokens"], 128000)
            self.assertTrue(model["capabilities"]["supports"]["vision"])
            self.assertTrue(model["capabilities"]["supports"]["toolCalls"])
            self.assertTrue(model["capabilities"]["supports"]["thinking"])

        self.assertEqual(
            models[0]["capabilities"]["supports"]["reasoning_effort"],
            ["low", "medium", "high", "xhigh", "max"],
        )
        self.assertEqual(
            models[1]["capabilities"]["supports"]["reasoning_effort"],
            ["none", "low", "medium", "high", "xhigh", "max"],
        )
        self.assertNotIn("capabilities", models[2])

    def test_every_model_this_project_deploys_has_a_capability_profile(self):
        pinned = {model["alias"]: model["name"] for model in pinned_models()}
        _, models = proxy.provider_entries("", [], pinned)

        self.assertEqual([model["id"] for model in models], list(pinned))
        for model in models:
            with self.subTest(model["modelId"]):
                for field in proxy.CAPABILITY_FIELDS:
                    self.assertTrue(model[field])
                efforts = model["capabilities"]["supports"]["reasoning_effort"]
                self.assertIn("medium", efforts)

    def test_configure_completes_an_entry_written_without_capabilities(self):
        self.seed_catalog(
            deployment("astra", model="gpt-6.2-astra"),
            deployment("sol", model="gpt-6.2-sol"),
        )
        path = self.directory / "providers.json"
        proxy.configure(path, 4000)
        complete = json.loads(path.read_text(encoding="utf-8"))

        # As an earlier version wrote it, but with one limit the user chose.
        earlier = json.loads(json.dumps(complete))
        for model in earlier["models"]:
            for field in proxy.CAPABILITY_FIELDS:
                del model[field]
        earlier["models"][0]["maxPromptTokens"] = 100_000
        path.write_text(json.dumps(earlier), encoding="utf-8")

        proxy.configure(path, 4000)

        complete["models"][0]["maxPromptTokens"] = 100_000
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), complete)

    def test_provider_conflict_and_invalid_json_leave_original_untouched(self):
        self.seed_catalog(deployment("astra"))

        for original in (
            '{"providers":[{"name":"litellm","baseUrl":"elsewhere"}]}',
            '{"models":[{"id":"astra","provider":"litellm","wireModel":"other"}]}',
            "{",
            "null",
        ):
            with self.subTest(original=original):
                path = self.directory / "providers.json"
                path.write_bytes(original.encode())

                with self.assertRaises(ValueError):
                    proxy.configure(path, 4000)

                self.assertEqual(path.read_bytes(), original.encode())

    def codex_files(self):
        # The profile stores resolved paths; macOS temporary folders are links.
        home = self.directory.resolve() / "Codex & O'Brien"
        os.environ["CODEX_HOME"] = str(home)
        return home / "foundry.config.toml", home / "foundry.models.json"

    @unittest.skipIf(os.name == "nt", "symbolic links need privileges on Windows")
    @patch.object(proxy_codex, "_bundled_models", return_value={})
    def test_codex_follows_a_linked_home_but_refuses_linked_files(self, _):
        real = self.directory.resolve() / "dotfiles" / "codex"
        real.mkdir(parents=True)
        linked = self.directory / "linked-codex"
        linked.symlink_to(real, target_is_directory=True)
        os.environ["CODEX_HOME"] = str(linked)
        self.seed_catalog(deployment("astra"))
        args = ["configure", "--client", "codex"]

        self.assertEqual(proxy.main(args), 0, self.stderr.getvalue())
        profile, catalog = real / "foundry.config.toml", real / "foundry.models.json"
        config = tomllib.loads(profile.read_text(encoding="utf-8"))
        self.assertEqual(Path(config["model_catalog_json"]), catalog)

        moved = real / "elsewhere.json"
        catalog.rename(moved)
        catalog.symlink_to(moved)
        before = profile.read_bytes(), moved.read_bytes()
        self.seed_catalog(deployment("terra"))
        self.assertEqual(proxy.main(args), 1)
        self.assertIn("Refusing symbolic link", self.stderr.getvalue())
        self.assertEqual((profile.read_bytes(), moved.read_bytes()), before)

    @patch.object(proxy_codex, "_bundled_models", return_value={})
    def test_configure_reads_an_existing_proxy_key_from_any_directory(self, _):
        profile, _catalog = self.codex_files()
        self.seed_catalog(deployment("astra"))
        shared = self.directory / "session" / "proxy.key"
        token = proxy.proxy_key(shared, create=True)
        os.environ["COPILOT_PROVIDERS_CONFIG"] = str(self.directory / "p.json")

        with contextlib.chdir(self.directory):
            relative = str(shared.relative_to(self.directory))
            for client in ("codex", "copilot"):
                args = ["configure", "--client", client]
                self.assertEqual(
                    proxy.main([*args, "--existing-proxy-key", relative]),
                    0,
                    self.stderr.getvalue(),
                )

        auth = tomllib.loads(profile.read_text(encoding="utf-8"))["model_providers"][
            proxy_codex.PROVIDER
        ]["auth"]
        codex_output = subprocess.check_output(
            [auth["command"], *auth["args"]], cwd=self.directory / "session", text=True
        )
        self.assertEqual(codex_output.strip(), token)

        providers = json.loads((self.directory / "p.json").read_bytes())
        command = providers["providers"][0]["apiKeyCommand"]
        copilot_output = subprocess.check_output(
            command, shell=True, cwd=self.directory / "session", text=True
        )
        self.assertEqual(copilot_output.strip(), token)
        self.assertFalse(self.key.exists())

    @patch.object(proxy_codex, "_bundled_models", return_value={})
    def test_configure_refuses_a_missing_existing_proxy_key(self, _):
        profile, catalog = self.codex_files()
        self.seed_catalog(deployment("astra"))
        missing = self.directory / "missing.key"
        args = ["configure", "--client", "codex", "--existing-proxy-key", str(missing)]

        self.assertEqual(proxy.main(args), 1)
        self.assertFalse(profile.exists() or catalog.exists() or missing.exists())

    def test_codex_profile_uses_only_served_aliases_and_reads_the_local_key(self):
        profile, catalog = self.codex_files()
        profile.parent.mkdir()
        base = profile.parent / "config.toml"
        base.write_text('model = "keep-me"\n')
        credentials = self.seed_catalog(*mixed_deployments(), deployment("unknown"))
        bundled = {
            "slug": "updated-astra",
            "context_window": 123456,
            "upgrade": {"model": "elsewhere"},
            "supported_reasoning_levels": [{"effort": "high"}],
        }
        with (
            patch.object(shutil, "which", return_value="codex"),
            patch.object(subprocess, "run") as run,
        ):
            run.return_value.stdout = json.dumps({"models": [bundled]}).encode()
            code = proxy.main(
                [
                    "configure",
                    "--client",
                    "codex",
                    "--port",
                    "4011",
                    "--credentials",
                    str(credentials),
                    "--default-model",
                    "Second-Astra",
                ]
            )
            self.assertEqual(code, 0, self.stderr.getvalue())
            self.assertEqual(
                run.call_args.args[0], ["codex", "debug", "models", "--bundled"]
            )

        self.assertFalse(self.key.exists())
        self.assertEqual(base.read_text(), 'model = "keep-me"\n')
        config = tomllib.loads(profile.read_text(encoding="utf-8"))
        self.assertEqual(config["model"], "Second-Astra")
        self.assertEqual(Path(config["model_catalog_json"]), catalog)
        provider = config["model_providers"][config["model_provider"]]
        self.assertEqual(provider["base_url"], "http://127.0.0.1:4011/v1")
        self.assertEqual(provider["wire_api"], "responses")
        auth = provider["auth"]
        command = [auth["command"], *auth["args"]]
        for _ in range(2):
            token = proxy.proxy_key(self.key, create=True)
            output = subprocess.check_output(command, cwd=self.directory, text=True)
            self.assertTrue(output.strip() == token)
            self.key.unlink()

        entries = json.loads(catalog.read_bytes())["models"]
        self.assertEqual(
            [m["slug"] for m in entries], ["astra", "Second-Astra", "unknown"]
        )
        for entry in entries[:2]:
            self.assertIn(entry["slug"], entry["display_name"])
            self.assertEqual(entry["context_window"], 123456)
            self.assertEqual(
                entry["supported_reasoning_levels"],
                bundled["supported_reasoning_levels"],
            )
            self.assertIsNone(entry["upgrade"])
        self.assertEqual(entries[2]["supported_reasoning_levels"], [])
        self.assertIn("basic settings for unknown", self.stderr.getvalue())

    @patch.object(proxy_codex, "_bundled_models", return_value={})
    def test_codex_refresh_preserves_a_live_default_and_removes_retired_routes(self, _):
        profile, catalog = self.codex_files()
        self.seed_catalog(deployment("astra"), deployment("terra"))
        args = ["configure", "--client", "codex"]
        self.assertEqual(proxy.main([*args, "--default-model", "terra"]), 0)
        with patch.object(proxy_codex, "atomic_write") as write:
            self.assertEqual(proxy.main(args), 0)
            write.assert_not_called()

        self.seed_catalog(deployment("sol"), deployment("terra"))
        self.assertEqual(proxy.main([*args, "--port", "4444"]), 0)
        config = tomllib.loads(profile.read_text(encoding="utf-8"))
        self.assertEqual(config["model"], "terra")
        self.assertIn(
            ":4444/v1", config["model_providers"][config["model_provider"]]["base_url"]
        )
        self.assertEqual(
            [m["slug"] for m in json.loads(catalog.read_bytes())["models"]],
            ["sol", "terra"],
        )

        self.seed_catalog(deployment("sol"))
        self.assertEqual(proxy.main(args), 0)
        self.assertEqual(
            tomllib.loads(profile.read_text(encoding="utf-8"))["model"], "sol"
        )

    @patch.object(proxy_codex, "_bundled_models", return_value={})
    def test_codex_keeps_picker_and_project_settings_when_the_port_changes(self, _):
        profile, _catalog = self.codex_files()
        self.seed_catalog(deployment("astra"), deployment("terra"))
        args = ["configure", "--client", "codex"]
        self.assertEqual(proxy.main(args), 0)
        text = profile.read_text(encoding="utf-8").replace(
            'model = "astra"', 'model = "terra"\nmodel_reasoning_effort = "low"'
        )
        settings = '\n[projects."example"]\ntrust_level = "trusted" # keep\n'
        profile.write_text(text + settings, encoding="utf-8")
        self.assertEqual(proxy.main([*args, "--port", "4555"]), 0)
        updated = profile.read_text(encoding="utf-8")
        config = tomllib.loads(updated)
        self.assertEqual(config["model"], "terra")
        self.assertEqual(config["model_reasoning_effort"], "low")
        self.assertIn(":4555/v1", updated)
        self.assertIn(settings, updated)

    @patch.object(proxy_codex, "_bundled_models", return_value={})
    def test_codex_refuses_edits_to_either_file(self, _):
        profile, catalog = self.codex_files()
        self.seed_catalog(deployment("astra"))
        args = ["configure", "--client", "codex"]
        self.assertEqual(proxy.main(args), 0)
        for path in (profile, catalog):
            with self.subTest(path=path):
                original = path.read_bytes()
                changed = (
                    original.replace(b":4000/v1", b":4010/v1")
                    if path == profile
                    else original + b"\n"
                )
                path.write_bytes(changed)
                before = profile.read_bytes(), catalog.read_bytes()
                self.assertEqual(proxy.main([*args, "--port", "4011"]), 1)
                self.assertEqual((profile.read_bytes(), catalog.read_bytes()), before)
                path.write_bytes(original)

    @patch.object(proxy_codex, "_bundled_models", return_value={})
    def test_codex_failed_profile_write_restores_the_previous_catalog(self, _):
        profile, catalog = self.codex_files()
        self.seed_catalog(deployment("astra"))
        args = ["configure", "--client", "codex"]
        self.assertEqual(proxy.main(args), 0)
        before = profile.read_bytes(), catalog.read_bytes()
        self.seed_catalog(deployment("terra"))

        def write(path, text, *, replace=True):
            if path == profile:
                raise OSError("profile is read-only")
            proxy.atomic_write(path, text, replace=replace)

        with patch.object(proxy_codex, "atomic_write", side_effect=write):
            self.assertEqual(proxy.main(args), 1)
        self.assertEqual((profile.read_bytes(), catalog.read_bytes()), before)

    def test_codex_invalid_options_or_unavailable_cli_do_not_publish_files(self):
        profile, catalog = self.codex_files()
        self.seed_catalog(deployment("astra"))
        providers = self.directory / "providers.json"
        os.environ["COPILOT_PROVIDERS_CONFIG"] = str(providers)
        args = ["configure", "--client", "codex"]
        with patch.object(shutil, "which", return_value=None):
            self.assertEqual(proxy.main([*args, "--default-model", "missing"]), 1)
            self.assertIn("Unknown deployment", self.stderr.getvalue())
            self.assertEqual(proxy.main([*args, "--providers-file", str(providers)]), 1)
            self.assertEqual(proxy.main(["configure", "--default-model", "astra"]), 1)
            self.assertEqual(proxy.main(args), 1)
            self.assertIn("Codex CLI was not found", self.stderr.getvalue())
        self.assertFalse(any(path.exists() for path in (profile, catalog, providers)))

    def test_existing_legacy_files_are_data_not_shell_programs(self):
        endpoint = "https://sample.openai.azure.com/openai/v1"
        ps = self.directory / "foundry.env.ps1"
        ps.write_text(
            f"$env:{proxy.BASE_VAR} = '{endpoint}'\n"
            f"$env:{proxy.KEY_VAR} = 'test-secret'\nthrow 'do not execute'\n"
        )
        sh = self.directory / "foundry.env.sh"
        sh.write_text(
            f"export {proxy.BASE_VAR}={endpoint}\n"
            f"export {proxy.KEY_VAR}=test-secret\nexit 1\n"
        )

        with patch.dict(os.environ, clear=True):
            self.assertEqual(proxy.azure_credentials(), (endpoint, "test-secret"))

            ps.unlink()

            self.assertEqual(proxy.azure_credentials(), (endpoint, "test-secret"))

    @unittest.skipIf(os.name == "nt", "symbolic links need privileges on Windows")
    def test_proxy_and_commands_refuse_the_same_linked_credentials(self):
        secrets = self.directory.resolve() / "linked"
        secrets.mkdir()
        elsewhere = self.directory / "elsewhere.json"
        elsewhere.write_text(
            '{"endpoint":"https://first.example", "api_key":"private"}',
            encoding="utf-8",
        )
        link = secrets / "foundry.json"
        link.symlink_to(elsewhere)
        # A dangling link must not make either of them fall back to this file.
        (secrets / "foundry.env.sh").write_text(
            f"export {proxy.BASE_VAR}=https://old.example\n"
            f"export {proxy.KEY_VAR}=old-secret\n",
            encoding="utf-8",
        )

        with (
            patch.dict(os.environ, clear=True),
            patch.object(paths, "secrets", return_value=secrets),
        ):
            # Naming the file is a choice, so a link is followed then.
            self.assertEqual(
                proxy.azure_credentials(link),
                ("https://first.example/openai/v1", "private"),
            )
            for state in ("live", "dangling"):
                with self.subTest(state):
                    with self.assertRaisesRegex(OSError, "Refusing symbolic link"):
                        proxy.azure_credentials()
                    with self.assertRaisesRegex(FoundryError, "is not a link"):
                        foundry_account.read_json_credentials()
                elsewhere.unlink(missing_ok=True)

    def test_unusable_credentials_are_refused_wherever_they_come_from(self):
        path = self.directory / "foundry.json"
        with patch.dict(os.environ, clear=True):
            with self.assertRaisesRegex(FileNotFoundError, "No Foundry credentials"):
                proxy.azure_credentials()

            for text, message in (
                ("[]", "JSON object"),
                ('{"endpoint":"https://a.example"}', "nonempty Foundry API key"),
                (
                    '{"endpoint":"https://a.example","api_key":"a b"}',
                    "nonempty Foundry API key",
                ),
            ):
                path.write_text(text, encoding="utf-8")
                for source in (None, path):
                    with (
                        self.subTest(text=text, explicit=source is not None),
                        self.assertRaisesRegex(ValueError, message),
                    ):
                        proxy.azure_credentials(source)

            with self.assertRaisesRegex(ValueError, r"legacy \.ps1/\.sh"):
                proxy.azure_credentials(self.directory / "foundry.txt")

    def test_credential_sources_are_never_mixed(self):
        path = self.directory / "foundry.json"
        path.write_text('{"endpoint":"https://first.example", "api_key":"private"}')

        with patch.dict(
            os.environ, {proxy.BASE_VAR: "https://second.example"}, clear=True
        ):
            with self.assertRaises(ValueError):
                proxy.azure_credentials()

            self.assertEqual(
                proxy.azure_credentials(path),
                ("https://first.example/openai/v1", "private"),
            )

        path.write_text('{"endpoint":"http://outside.example", "api_key":"private"}')

        with self.assertRaises(ValueError):
            proxy.azure_credentials(path)

    def test_proxy_key_is_stable_and_resolves_from_another_cwd(self):
        token = proxy.proxy_key(self.key, create=True)
        provider, _ = proxy.provider_entries(
            proxy.base_url(4000), proxy.key_argv(self.key), {}
        )

        self.assertEqual(proxy.proxy_key(self.key, create=True), token)
        self.assertEqual(
            subprocess.check_output(
                provider["apiKeyCommand"], shell=True, cwd=self.directory, text=True
            ).strip(),
            token,
        )

        self.key.write_text("unexpected")

        with self.assertRaises(ValueError):
            proxy.proxy_key(self.key, create=True)

        self.assertEqual(self.key.read_text(), "unexpected")

    def test_check_rejects_missing_models_and_non_catalog_responses(self):
        self.seed_catalog(deployment("astra"))
        token = proxy.proxy_key(self.key, create=True)

        for payload, error in (
            (b'{"data":[{"id":"terra"}]}', "Missing proxy models"),
            (b'{"data":null}', "invalid /v1/models"),
        ):
            with (
                self.subTest(payload=payload),
                patch.object(proxy, "HTTPConnection") as connect,
            ):
                response = Reply(payload)
                connect.return_value.getresponse.return_value = response

                with self.assertRaisesRegex(ValueError, error):
                    proxy.check(4011)

                connect.return_value.request.assert_called_once_with(
                    "GET", "/v1/models", headers={"Authorization": f"Bearer {token}"}
                )

    def assert_one_worker(self, arguments):
        """The real server's argument check accepts them and adds nothing."""
        self.assertEqual(
            foundry_proxy_server.single_worker_arguments(arguments), arguments
        )
        self.assertEqual(arguments[arguments.index("--num_workers") + 1], "1")

    def test_bare_proxy_command_starts_with_default_settings(self):
        with patch.object(proxy, "start", return_value=17) as start:
            self.assertEqual(proxy.main([]), 17)

        start.assert_called_once_with(4000, None, None)

    def test_managed_launch_uses_isolated_state_checks_proxy_and_cleans_up(self):
        credentials = self.seed_catalog(deployment("astra"))
        home = self.directory / "isolated home"
        os.environ.update(
            COPILOT_HOME=str(self.directory / "other"),
            COPILOT_PROVIDERS_CONFIG="unrelated.json",
            COPILOT_OFFLINE="true",
            COPILOT_PROVIDER_BASE_URL="https://unrelated.example",
            AZURE_API_KEY="do-not-forward",
        )
        events = []

        def ready(process, port, token, models):
            self.assertEqual(port, 4011)
            self.assertEqual(token, spawn.call_args.kwargs["env"]["LITELLM_MASTER_KEY"])
            self.assertEqual(set(models), {"astra"})

            events.append("ready")

        def copilot(command, env, check):
            self.assertEqual(command, ["copilot-path", "--model", "litellm/astra"])
            self.assertEqual(env["COPILOT_HOME"], str(home))
            self.assertNotIn("COPILOT_OFFLINE", env)
            self.assertNotIn("COPILOT_PROVIDER_BASE_URL", env)
            self.assertNotIn("AZURE_API_KEY", env)

            doc = json.loads(Path(env["COPILOT_PROVIDERS_CONFIG"]).read_bytes())

            self.assertEqual(doc["providers"][0]["baseUrl"], "http://127.0.0.1:4011/v1")
            self.assertEqual([model["id"] for model in doc["models"]], ["astra"])
            self.assertFalse(self.key.exists())

            events.append("copilot")
            return subprocess.CompletedProcess(command, 17)

        with (
            patch.object(proxy.shutil, "which", return_value="copilot-path"),
            patch.object(proxy, "launch_port", return_value=4011),
            patch.object(proxy.subprocess, "Popen") as spawn,
            patch.object(proxy, "wait_for_proxy", side_effect=ready),
            patch.object(proxy.subprocess, "run", side_effect=copilot),
            patch.object(
                proxy, "stop_proxy", side_effect=lambda _: events.append("stop")
            ) as stop,
        ):
            result = proxy.main(
                [
                    "launch",
                    "--home",
                    str(home),
                    "--credentials",
                    str(credentials),
                    "--",
                    "--model",
                    "litellm/astra",
                ]
            )

            stop.assert_called_once_with(spawn.return_value)

        self.assertEqual(result, 17)
        self.assertEqual(events, ["ready", "copilot", "stop"])
        self.assertEqual(list(home.iterdir()), [])
        self.assertEqual(os.environ["COPILOT_PROVIDERS_CONFIG"], "unrelated.json")

    @unittest.skipUnless(os.name == "nt", "Windows npm launcher")
    def test_managed_launch_uses_npm_loader_without_shell(self):
        self.seed_catalog(deployment("astra"))
        bin_dir = self.directory / "npm bin"
        loader = bin_dir / "node_modules" / "@github" / "copilot" / "npm-loader.js"
        loader.parent.mkdir(parents=True)
        loader.touch()
        (bin_dir / "copilot.cmd").touch()
        node = bin_dir / "node.exe"
        node.touch()
        args = ["--prompt", "A & B | %PATH%"]

        with (
            patch.dict(os.environ, {"PATH": str(bin_dir)}),
            patch.object(proxy, "launch_port", return_value=4011),
            patch.object(proxy.subprocess, "Popen"),
            patch.object(proxy, "wait_for_proxy"),
            patch.object(proxy.subprocess, "run") as run,
            patch.object(proxy, "stop_proxy"),
        ):
            run.return_value.returncode = 17

            self.assertEqual(
                proxy.launch(self.directory / "isolated", 0, None, args), 17
            )

        self.assertEqual(run.call_args.args[0], [str(node), str(loader), *args])
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_managed_launch_failure_never_starts_copilot_and_stops_its_proxy(self):
        self.seed_catalog(deployment("astra"))
        home = self.directory / "isolated"

        with (
            patch.object(proxy.shutil, "which", return_value="copilot-path"),
            patch.object(proxy, "launch_port", return_value=4011),
            patch.object(proxy.subprocess, "Popen") as spawn,
            patch.object(proxy, "wait_for_proxy", side_effect=ValueError("not ready")),
            patch.object(proxy.subprocess, "run") as run,
            patch.object(proxy, "stop_proxy") as stop,
        ):
            self.assertEqual(proxy.main(["launch", "--home", str(home)]), 1)
            run.assert_not_called()
            stop.assert_called_once_with(spawn.return_value)

        self.assertEqual(list(home.iterdir()), [])

    def test_start_passes_secrets_only_to_child_and_binds_loopback(self):
        self.seed_catalog(deployment("test-route"))

        with (
            patch.dict(
                os.environ,
                {
                    proxy.BASE_VAR: "https://test.example",
                    proxy.KEY_VAR: "fake-upstream",
                },
                clear=True,
            ),
            patch.object(proxy.subprocess, "Popen", return_value=worker(17)) as run,
        ):
            self.assertEqual(proxy.start(4012, None), 17)
            self.assertNotIn("LITELLM_MASTER_KEY", os.environ)

        args, kwargs = run.call_args

        self.assertEqual(
            args[0][1:3], ["-m", "foundry_local_proxy.foundry_proxy_server"]
        )
        self.assert_one_worker(args[0][3:])
        self.assertEqual(args[0][-4:], ["--host", "127.0.0.1", "--port", "4012"])
        self.assertNotIn("fake-upstream", args[0])
        self.assertEqual(kwargs["env"]["AZURE_API_KEY"], "fake-upstream")
        self.assertEqual(kwargs["env"]["LITELLM_MASTER_KEY"], proxy.proxy_key(self.key))
        # LiteLLM imports from its working directory, so it must not be the user's.
        self.assertEqual(kwargs["cwd"], paths.IMPORT_ROOT)

    def test_synced_proxy_uses_matching_azure_limits_and_omits_missing_routes(self):
        endpoint = "https://test.example/openai/v1"
        tracked = yaml.safe_load(paths.POLICY.read_text(encoding="utf-8"))
        tracked["foundry_sync"] = {"local_caps": {"ASTRA": {"tpm": 80000}}}
        path = self.directory / "policy.yaml"
        path.write_text(yaml.safe_dump(tracked), encoding="utf-8")
        credentials = self.seed_catalog(*mixed_deployments())

        # Age the snapshot so that the staleness warning appears.
        snapshot_path = foundry_deployments.snapshot_path(self.directory, endpoint)
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        snapshot["synced_at"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")

        def launch(args, **kwargs):
            generated = Path(args[args.index("--config") + 1])
            conf = yaml.safe_load(generated.read_text(encoding="utf-8"))

            self.assertEqual(conf["router_settings"], tracked["router_settings"])
            self.assertEqual(conf["litellm_settings"], tracked["litellm_settings"])
            self.assertFalse(conf["litellm_settings"]["drop_params"])
            self.assertNotIn("foundry_sync", conf)
            self.assertEqual(
                [entry["model_name"] for entry in conf["model_list"]],
                ["astra", "Second-Astra"],
            )

            astra, second = conf["model_list"]

            self.assertEqual(astra["model_info"]["base_model"], "azure/updated-astra")
            self.assertEqual(astra["litellm_params"]["tpm"], 80000)
            self.assertNotIn("rpm", astra["litellm_params"])
            self.assertEqual(second["litellm_params"]["model"], "azure/Second-Astra")
            self.assertNotIn("tpm", second["litellm_params"])

            return worker()

        with (
            patch.object(paths, "POLICY", path),
            patch.object(proxy.subprocess, "Popen", side_effect=launch) as run,
        ):
            self.assertEqual(proxy.start(4000, credentials), 0)
            args = run.call_args.args[0]
            self.assertFalse(Path(args[args.index("--config") + 1]).exists())

            providers = self.directory / "providers.json"
            proxy.configure(providers, 4000, credentials)

            self.assertEqual(
                [model["id"] for model in json.loads(providers.read_bytes())["models"]],
                ["astra", "Second-Astra"],
            )

            with patch.object(proxy, "HTTPConnection") as connect:
                reply = Reply(
                    b'{"data":[{"id":"astra"},{"id":"Second-Astra"},{"id":"luna"}]}'
                )
                connect.return_value.getresponse.return_value = reply

                with self.assertRaisesRegex(
                    ValueError, "Unexpected proxy models: luna"
                ):
                    proxy.check(4000, credentials=credentials)

        for note in (
            "older than 24 hours",
            "Omitting embeddings",
            "Omitting third-party",
            "Omitting terra",
            "Omitting paused-route: Azure deployment is paused",
            "no usable Azure RPM",
        ):
            self.assertIn(note, self.stderr.getvalue())

    def test_admission_policy_reaches_each_route_and_is_validated(self):
        endpoint = "https://test.example/openai/v1"
        self.seed_catalog(*mixed_deployments(), endpoint=endpoint)
        tracked = yaml.safe_load(paths.POLICY.read_text(encoding="utf-8"))
        path = self.directory / "policy.yaml"

        # The tracked policy only documents the section, so routes stay as before.
        path.write_text(yaml.safe_dump(tracked), encoding="utf-8")
        config, _ = foundry_deployments.effective_config(path, self.directory, endpoint)
        self.assertNotIn("foundry_admission", config["model_list"][0]["model_info"])
        self.assertNotIn(
            "optional_pre_call_checks", config["router_settings"]
        )  # LiteLLM's UTC-minute limiter is not used.

        tracked["foundry_admission"] = {
            "max_wait_seconds": 60,
            "deployments": {"ASTRA": {"context_tokens": 400000}},
        }
        path.write_text(yaml.safe_dump(tracked), encoding="utf-8")
        config, _ = foundry_deployments.effective_config(path, self.directory, endpoint)

        self.assertNotIn("foundry_admission", config)
        astra, second = (entry["model_info"] for entry in config["model_list"])
        self.assertEqual(astra["foundry_admission"]["context_tokens"], 400000)
        self.assertEqual(astra["foundry_admission"]["max_wait_seconds"], 60)
        self.assertIsNone(second["foundry_admission"]["context_tokens"])
        self.assertEqual(second["foundry_admission"]["max_wait_seconds"], 60)

        for invalid, message in (
            ({"deployments": []}, "must map"),
            ({"deployments": False}, "must map"),
            ({"deployments": {"astra": None}}, "astra must be a map"),
            ({"deployments": {"bad name!": {}}}, "not a deployment name"),
            ({"deployments": {"A": {"max_queue": 0}, "a": {}}}, "more than once"),
            ({"deployments": {"a": {}, "A": {"max_queue": 0}}}, "more than once"),
            ({"deployments": {3: {}}}, "3 is not a deployment name"),
            ({"surprise": 2, 42: 3}, "42"),
            (False, "map of settings"),
            ({"max_queue": 0}, "max_queue"),
            ({"deployments": {"astra": {"oops": 1}}}, "Unknown"),
            ({"deployments": ["astra"]}, "deployments"),
            ([], "map of settings"),
        ):
            tracked["foundry_admission"] = invalid
            path.write_text(yaml.safe_dump(tracked), encoding="utf-8")
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesRegex(ValueError, message),
            ):
                foundry_deployments.effective_config(path, self.directory, endpoint)

    def test_policy_names_that_match_no_deployment_are_reported(self):
        endpoint = "https://test.example/openai/v1"
        self.seed_catalog(*mixed_deployments(), endpoint=endpoint)
        policy = yaml.safe_load(paths.POLICY.read_text(encoding="utf-8"))
        path = self.directory / "policy.yaml"

        def unmatched(caps, overrides):
            policy["foundry_sync"] = {"local_caps": caps}
            policy["foundry_admission"] = {"deployments": overrides}
            path.write_text(yaml.safe_dump(policy), encoding="utf-8")
            _, notes = foundry_deployments.effective_config(
                path, self.directory, endpoint
            )
            return [note for note in notes if "no deployment is named" in note]

        # Names ignore case, and a deployment that is no route is still known.
        self.assertEqual(
            unmatched({"ASTRA": {"tpm": 1}, "terra": {"rpm": 1}}, {"Astra": {}}), []
        )

        caps, override = unmatched(
            {"astra": {"tpm": 1}, "astr": {"tpm": 1}}, {"asta": {"max_queue": 1}}
        )
        self.assertIn("foundry_sync.local_caps: no deployment is named 'astr'", caps)
        self.assertIn(
            "foundry_admission.deployments: no deployment is named 'asta'", override
        )

    def test_generated_routes_and_policy_leave_retries_to_the_controller(self):
        endpoint = "https://test.example/openai/v1"
        self.seed_catalog(*mixed_deployments(), endpoint=endpoint)
        config, _ = foundry_deployments.effective_config(
            paths.POLICY, self.directory, endpoint
        )

        self.assertTrue(config["model_list"])
        for route in config["model_list"]:
            self.assertEqual(route["litellm_params"]["num_retries"], 0)
        router = config["router_settings"]
        self.assertEqual(router["num_retries"], 0)
        self.assertFalse(any(router["retry_policy"].values()))
        self.assertEqual(router["retry_policy"]["DefaultRetries"], 0)
        for key in ("fallbacks", "model_group_retry_policy", "default_fallbacks"):
            self.assertNotIn(key, router)
            self.assertNotIn(key, config["litellm_settings"])

    def test_policy_may_not_give_litellm_retries_of_its_own(self):
        endpoint = "https://test.example/openai/v1"
        self.seed_catalog(*mixed_deployments(), endpoint=endpoint)
        tracked = yaml.safe_load(paths.POLICY.read_text(encoding="utf-8"))
        path = self.directory / "policy.yaml"

        for section, key, value in (
            ("router_settings", "num_retries", 2),
            ("router_settings", "fallbacks", [{"astra": ["sol"]}]),
            ("router_settings", "context_window_fallbacks", [{"astra": ["sol"]}]),
            ("router_settings", "content_policy_fallbacks", [{"astra": ["sol"]}]),
            ("router_settings", "default_fallbacks", ["sol"]),
            (
                "router_settings",
                "model_group_retry_policy",
                {"astra": {"DefaultRetries": 1}},
            ),
            ("router_settings", "enable_mid_stream_fallback_continuation", True),
            ("router_settings", "retry_policy", {"DefaultRetries": 1}),
            ("router_settings", "retry_policy", {"TimeoutErrorRetries": 3}),
            ("litellm_settings", "num_retries", 3),
            ("litellm_settings", "fallbacks", [{"astra": ["sol"]}]),
        ):
            candidate = yaml.safe_load(yaml.safe_dump(tracked))
            settings = candidate[section]
            current = settings.get(key)

            # Merge mappings so the policy's other entries stay as tracked.
            if isinstance(current, dict) and isinstance(value, dict):
                settings[key] = {**current, **value}
            else:
                settings[key] = value

            path.write_text(yaml.safe_dump(candidate), encoding="utf-8")
            with (
                self.subTest(section=section, key=key),
                self.assertRaisesRegex(ValueError, f"{section}.{key} would let"),
            ):
                foundry_deployments.effective_config(path, self.directory, endpoint)

    def test_status_prints_the_admission_snapshot(self):
        proxy.proxy_key(self.key, create=True)
        with patch.object(proxy, "HTTPConnection") as connect:
            connect.return_value.getresponse.return_value = Reply(
                b'{"deployments": {"astra": {"queue": {"depth": 0}}}}'
            )
            output = StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(proxy.main(["status", "--port", "4100"]), 0)

        request = connect.return_value.request.call_args
        self.assertEqual(request.args[:2], ("GET", "/foundry/admission"))
        self.assertTrue(
            request.kwargs["headers"]["Authorization"].startswith("Bearer sk-")
        )
        self.assertEqual(
            json.loads(output.getvalue())["deployments"]["astra"]["queue"], {"depth": 0}
        )
        self.assertEqual(connect.call_args.args[:2], (proxy.HOST, 4100))

    def test_proxy_uses_same_snapshot_for_explicit_default_https_port(self):
        endpoint = "https://test.example/openai/v1"
        self.seed_catalog(deployment("astra"), endpoint=endpoint)

        for configured in (
            "https://TEST.example:443",
            "https://test.example:443/openai/v1/",
        ):
            with (
                self.subTest(endpoint=configured),
                patch.dict(
                    os.environ, {proxy.BASE_VAR: configured, proxy.KEY_VAR: "test"}
                ),
            ):
                self.assertEqual(proxy.azure_credentials()[0], endpoint)
                self.assertEqual(proxy.catalog(), {"astra": "gpt-test"})
                self.assertEqual(
                    foundry_deployments.snapshot_path(self.directory, configured),
                    foundry_deployments.snapshot_path(self.directory, endpoint),
                )

        with (
            patch.dict(
                os.environ,
                {proxy.BASE_VAR: "https://test.example:8443", proxy.KEY_VAR: "test"},
            ),
            self.assertRaisesRegex(
                ValueError, "No deployment snapshot for this endpoint"
            ),
        ):
            proxy.catalog()

    def test_proxy_does_not_apply_another_endpoints_snapshot(self):
        endpoint = "https://test.example/openai/v1"
        self.seed_catalog(deployment("astra"), endpoint=endpoint)
        other = foundry_deployments.snapshot_path(
            self.directory, "https://other.example/openai/v1"
        )

        with patch.dict(
            os.environ,
            {proxy.BASE_VAR: "https://other.example", proxy.KEY_VAR: "test"},
            clear=True,
        ):
            with self.assertRaisesRegex(
                ValueError, "No deployment snapshot for this endpoint"
            ):
                proxy.catalog()

            other.write_bytes(
                foundry_deployments.snapshot_path(self.directory, endpoint).read_bytes()
            )

            with self.assertRaisesRegex(ValueError, "mismatched deployment snapshot"):
                proxy.catalog()

    def test_old_partial_or_empty_snapshot_does_not_resurrect_static_routes(self):
        self.seed_catalog()

        with self.assertRaisesRegex(
            ValueError, "No healthy Azure OpenAI Responses deployments"
        ):
            proxy.catalog()

        path = foundry_deployments.snapshot_path(
            self.directory, "https://test.example/openai/v1"
        )
        snapshot = json.loads(path.read_bytes())

        for schema in (1, 2):
            with self.subTest(schema=schema):
                snapshot["schema"] = schema
                path.write_text(json.dumps(snapshot), encoding="utf-8")

                with self.assertRaisesRegex(ValueError, "rerun .*sync-deployments"):
                    proxy.catalog()

    def test_existing_session_key_is_read_only_and_does_not_create_a_new_key(self):
        self.seed_catalog(deployment("astra"))
        path = self.directory / "master.key"
        old_key = "sk-" + "ab" * 24

        with patch.object(proxy.subprocess, "Popen", return_value=worker()) as run:
            with self.assertRaises(FileNotFoundError):
                proxy.start(4000, None, path)

            run.assert_not_called()

            path.write_text(old_key)
            proxy.start(4000, None, path)

            self.assertEqual(run.call_args.kwargs["env"]["LITELLM_MASTER_KEY"], old_key)
            self.assertFalse(self.key.exists())

    def test_sigterm_stops_the_worker_and_removes_the_runtime_files(self):
        self.seed_catalog(deployment("astra"))
        runtime = self.directory / "runtime"
        os.environ[paths.RUNTIME_VARIABLE] = str(runtime)
        before = signal.getsignal(signal.SIGTERM)

        process = Mock()
        process.poll.return_value = None
        # Sent while the worker runs, and again while it is being stopped.
        process.wait.side_effect = self.sigterm_while_waiting

        with (
            patch.object(proxy.subprocess, "Popen", return_value=process),
            self.assertRaises(SystemExit) as stopped,
        ):
            proxy.start(4000, None)

        self.assertEqual(stopped.exception.code, 0)
        process.terminate.assert_called_once_with()
        self.assertEqual(process.wait.call_count, 2)
        self.assertEqual(list(runtime.iterdir()), [])
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_sigterm_ends_a_managed_session_and_removes_its_key(self):
        self.seed_catalog(deployment("astra"))
        home = self.directory / "isolated home"

        with (
            patch.object(proxy.shutil, "which", return_value="copilot-path"),
            patch.object(proxy.subprocess, "Popen") as spawn,
            patch.object(proxy, "wait_for_proxy"),
            patch.object(
                proxy.subprocess, "run", side_effect=self.sigterm_while_waiting
            ),
            patch.object(proxy, "stop_proxy") as stop,
            self.assertRaises(SystemExit),
        ):
            proxy.launch(home, 0, None, [])

        stop.assert_called_once_with(spawn.return_value)
        self.assertEqual(list(home.iterdir()), [])

    @staticmethod
    def sigterm_while_waiting(*_, **__):
        signal.raise_signal(signal.SIGTERM)

    def test_waiting_reports_a_proxy_that_exits_early(self):
        process = Mock()
        process.poll.return_value = 3

        with self.assertRaisesRegex(ValueError, "exited with status 3"):
            proxy.wait_for_proxy(process, 4000, "token", {"astra"})

    def test_waiting_retries_until_the_models_are_listed(self):
        process = Mock()
        process.poll.return_value = None

        with (
            patch.object(proxy, "check_models", side_effect=[OSError, None]) as probe,
            patch.object(proxy.time, "sleep") as sleep,
        ):
            proxy.wait_for_proxy(process, 4000, "token", {"astra"})

        self.assertEqual(probe.call_count, 2)
        sleep.assert_called_once_with(0.2)

    def test_waiting_gives_up_after_a_minute(self):
        process = Mock()

        with (
            patch.object(proxy.time, "monotonic", side_effect=[0, 61]),
            self.assertRaisesRegex(ValueError, "not ready after 60 seconds"),
        ):
            proxy.wait_for_proxy(process, 4000, "token", {"astra"})

    def test_stopping_kills_a_proxy_that_ignores_terminate(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("litellm", 5), 0]

        proxy.stop_proxy(process)

        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()

    def test_stopping_leaves_an_exited_proxy_alone(self):
        process = Mock()
        process.poll.return_value = 0

        proxy.stop_proxy(process)

        process.terminate.assert_not_called()

    def test_missing_copilot_is_reported(self):
        with (
            patch.object(proxy.shutil, "which", return_value=None),
            self.assertRaisesRegex(ValueError, "Copilot CLI was not found"),
        ):
            proxy.copilot_command()
