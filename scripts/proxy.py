"""Configure Copilot, serve LiteLLM on loopback, or check its local model catalog."""

import argparse
import base64
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
import time

import yaml

if __package__:
    from .foundry_deployments import effective_config
    from .private_files import _reject_links, atomic_write
    from .upstream_credentials import BASE_VAR, KEY_VAR, legacy_pair, responses_endpoint
else:
    from foundry_deployments import effective_config
    from private_files import _reject_links, atomic_write
    from upstream_credentials import BASE_VAR, KEY_VAR, legacy_pair, responses_endpoint


ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "litellm.policy.yaml"
SECRETS = ROOT / ".secrets"
PROXY_KEY = SECRETS / "proxy.key"
HOST = "127.0.0.1"
PROVIDER = "litellm"
MODEL_CAPABILITIES = {
    "gpt-6.2": {
        "supports": {
            "vision": True,
            "toolCalls": True,
            "thinking": True,
            "reasoning_effort": ["minimal", "low", "medium", "high", "xhigh", "max"],
        },
    },
    "gpt-6.1": {
        "supports": {
            "vision": True,
            "toolCalls": True,
            "thinking": True,
            "reasoning_effort": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
        },
    },
}


def models_for(config):
    return {entry["model_name"]: entry["model_info"]["base_model"].removeprefix("azure/")
            for entry in config["model_list"]}


def catalog(credentials=None):
    endpoint, _ = azure_credentials(credentials)
    config, _ = effective_config(POLICY, ROOT, endpoint)
    return models_for(config)


def azure_credentials(path=None):
    if path is None and (BASE_VAR in os.environ or KEY_VAR in os.environ):
        endpoint, key = os.getenv(BASE_VAR), os.getenv(KEY_VAR)
    else:
        if path is None:
            candidates = [SECRETS / name for name in
                          ("foundry.json", "foundry.env.ps1", "foundry.env.sh")]
            path = next((candidate for candidate in candidates if candidate.is_file()), None)
            if path is None:
                raise FileNotFoundError("No Foundry credentials. Run the credentials helper or set "
                                 f"{BASE_VAR} and {KEY_VAR} for this process.")
        if path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError("Expected a credentials JSON object with endpoint and api_key.")
            endpoint, key = data.get("endpoint"), data.get("api_key")
        elif path.suffix in (".ps1", ".sh"):
            endpoint, key = legacy_pair(path)
        else:
            raise ValueError("Expected a credentials JSON or legacy .ps1/.sh file.")

    if not isinstance(key, str) or not key or any(c.isspace() for c in key):
        raise ValueError("A nonempty Foundry API key and its matching endpoint are required.")
    return responses_endpoint(endpoint), key


def proxy_key(path, *, create=False):
    if create and not path.exists():
        try:
            atomic_write(path, f"sk-{secrets.token_hex(32)}\n", replace=False)
        except FileExistsError:
            pass  # A concurrent start published its key first.
    key = path.read_text(encoding="ascii").strip()
    if not re.fullmatch("sk-(?:[0-9a-f]{48}|[0-9a-f]{64})", key):
        raise ValueError(f"Invalid local proxy key: {path}; refusing to replace it.")
    return key


def key_command(path):
    if os.name != "nt":
        return f"/bin/cat -- {shlex.quote(str(path))}"
    # EncodedCommand keeps arbitrary checkout names out of cmd.exe expansion.
    literal = str(path).replace("'", "''")
    command = f"[Console]::Write([IO.File]::ReadAllText('{literal}').Trim())"
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    return f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {encoded}"


def providers_path():
    override = os.getenv("COPILOT_PROVIDERS_CONFIG")
    home = os.getenv("COPILOT_HOME") or Path.home() / ".copilot"
    return Path(override or Path(home) / "providers.json").expanduser()


def provider_entries(port, key_path, catalog):
    provider = {"name": PROVIDER, "type": "openai", "baseUrl": f"http://{HOST}:{port}/v1",
                "wireApi": "responses", "apiKeyCommand": key_command(key_path)}
    models = []
    for alias, model in catalog.items():
        entry = {"id": alias, "provider": PROVIDER, "wireModel": alias, "modelId": model,
                 "name": f"{model} (Foundry: {alias})"}
        if capabilities := MODEL_CAPABILITIES.get(model.casefold()):
            entry.update(maxPromptTokens=922000, maxOutputTokens=128000,
                         capabilities=capabilities)
        models.append(entry)
    return provider, models


def configure(path, port, credentials=None):
    original = path.read_bytes() if path.exists() else None
    doc = json.loads(original) if original is not None else {}
    if not isinstance(doc, dict):
        raise ValueError("Expected an object in providers.json; file left unchanged.")
    provider, models = provider_entries(port, PROXY_KEY, catalog(credentials))
    changed = False
    for field, additions, identity in (("providers", [provider], ("name",)),
                                       ("models", models, ("provider", "id"))):
        entries = doc.setdefault(field, [])
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise ValueError(f"Expected a list of objects in {field}; file left unchanged.")
        for addition in additions:
            matches = [e for e in entries if all(e.get(k) == addition[k] for k in identity)]
            if not matches:
                entries.append(addition)
                changed = True
            else:
                expected = addition
                if field == "models" and matches[0].get("name") == f"{addition['modelId']} (Foundry)":
                    expected = dict(addition, name=matches[0]["name"])
                if len(matches) != 1 or any(matches[0].get(k) != v for k, v in expected.items()):
                    raise ValueError(f"Conflicting {field} entry for {addition['name']} in {path}. "
                                     "Resolve it or choose --providers-file; nothing was written.")
    if changed:
        if original != (path.read_bytes() if path.exists() else None):
            raise ValueError("Providers file changed during configuration; retry.")
        atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                     replace=original is not None)
    print(f"{'Configured' if changed else 'Already configured'}: {path}")


def prepare_proxy(credentials):
    endpoint, upstream_key = azure_credentials(credentials)
    config, notes = effective_config(POLICY, ROOT, endpoint)
    for note in notes:
        print(f"Warning: {note}", file=sys.stderr)
    return config, dict(os.environ, FOUNDRY_BASE_URL=endpoint, AZURE_API_KEY=upstream_key)


def write_config(directory, config):
    path = Path(directory) / "litellm.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path


def start(port, credentials, existing_key=None):
    config, env = prepare_proxy(credentials)
    executable = shutil.which("litellm", path=str(Path(sys.executable).parent))
    if not executable:
        raise ValueError("LiteLLM not found next to Python. Use uv run --locked.")
    env["LITELLM_MASTER_KEY"] = proxy_key(existing_key) if existing_key else proxy_key(PROXY_KEY, create=True)
    with TemporaryDirectory(prefix="foundry-proxy-") as directory:
        path = write_config(directory, config)
        result = subprocess.run([executable, "--config", str(path), "--host", HOST,
                                 "--port", str(port)], env=env, cwd=ROOT, check=False)
        return result.returncode


def check_models(port, token, expected, *, timeout=10):
    connection = HTTPConnection(HOST, port, timeout=timeout)
    try:
        connection.request("GET", "/v1/models", headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Local proxy returned HTTP {response.status} for /v1/models.")
        document = json.load(response)
        models = document.get("data") if isinstance(document, dict) else None
        if not isinstance(models, list) or not all(
                isinstance(m, dict) and isinstance(m.get("id"), str) for m in models):
            raise ValueError("Local proxy returned an invalid /v1/models catalog.")
        available = {model["id"] for model in models}
    finally:
        connection.close()
    if missing := expected - available:
        raise ValueError(f"Missing proxy models: {', '.join(sorted(missing))}")
    if extra := available - expected:
        raise ValueError(f"Unexpected proxy models: {', '.join(sorted(extra))}. Restart the proxy to apply changes.")


def check(port, existing_key=None, credentials=None):
    expected = catalog(credentials).keys()
    check_models(port, proxy_key(existing_key or PROXY_KEY), expected)
    print(f"Local proxy is ready: {', '.join(sorted(expected))}")


def launch_port(port):
    with socket.socket() as server:
        if os.name == "nt":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            server.bind((HOST, port))
        except OSError as error:
            raise ValueError(f"Cannot bind the managed proxy to {HOST}:{port}: {error}") from None
        return server.getsockname()[1]


def wait_for_proxy(process, port, token, expected):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if (code := process.poll()) is not None:
            raise ValueError(f"The managed LiteLLM process exited with status {code} before it was ready.")
        try:
            check_models(port, token, expected, timeout=1)
            return
        except (OSError, HTTPException):
            time.sleep(0.2)
    raise ValueError("The managed LiteLLM process was not ready after 60 seconds.")


def stop_proxy(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def copilot_command():
    if executable := shutil.which("copilot.exe" if os.name == "nt" else "copilot"):
        return [executable]
    if os.name == "nt" and (shim := shutil.which("copilot.cmd")):
        directory = Path(shim).parent
        loader = directory / "node_modules" / "@github" / "copilot" / "npm-loader.js"
        node = directory / "node.exe"
        executable = str(node) if node.is_file() else shutil.which("node.exe")
        if executable and loader.is_file():
            # Invoke the npm entry point directly so cmd.exe cannot reinterpret Copilot arguments.
            return [executable, str(loader)]
        raise ValueError("The Copilot npm shim was found, but Node.js or the Copilot npm loader is missing.")
    raise ValueError("GitHub Copilot CLI was not found. Install it before launching.")


def launch(home, port, credentials, copilot_args):
    copilot = copilot_command()
    home = Path(os.path.abspath(home.expanduser()))
    if home.resolve() == (Path.home() / ".copilot").resolve():
        raise ValueError("Choose an isolated Copilot home, not the default ~/.copilot.")
    _reject_links(home)
    config, proxy_env = prepare_proxy(credentials)
    catalog = models_for(config)
    port = launch_port(port)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_links(home)
    copilot_env = {k: v for k, v in os.environ.items()
                   if not k.startswith("COPILOT_PROVIDER_") and k not in {
                       "COPILOT_OFFLINE", BASE_VAR, KEY_VAR, "AZURE_API_KEY", "FOUNDRY_BASE_URL",
                       "LITELLM_MASTER_KEY"}}
    with TemporaryDirectory(prefix="foundry-session-", dir=home) as directory:
        runtime = Path(directory)
        key_path = runtime / "proxy.key"
        token = proxy_key(key_path, create=True)
        path = write_config(runtime, config)
        provider, models = provider_entries(port, key_path, catalog)
        providers = runtime / "providers.json"
        atomic_write(providers, json.dumps({"providers": [provider], "models": models}) + "\n")
        copilot_env.update(COPILOT_HOME=str(home), COPILOT_PROVIDERS_CONFIG=str(providers))
        proxy_env.update(LITELLM_MASTER_KEY=token, LITELLM_RUST_FIRST="false")
        proxy_env.pop("_LITELLM_GATEWAY_SUPERVISED", None)
        command = [sys.executable, "-m", "litellm.proxy.proxy_cli"]
        if os.name == "nt":
            # Bypass the venv redirector but still process its site-packages .pth files (e.g. pywin32).
            command = [sys._base_executable, "-c", "import site, sys; site.addsitedir(sys.argv.pop(1)); "
                       "from litellm.proxy.proxy_cli import run_server; run_server()", sysconfig.get_path("purelib")]
        process = subprocess.Popen([*command, "--config", str(path), "--host", HOST,
                                    "--port", str(port), "--num_workers", "1"],
                                   env=proxy_env, cwd=ROOT, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                                   start_new_session=os.name != "nt",
                                   creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        try:
            wait_for_proxy(process, port, token, catalog.keys())
            print(f"LiteLLM ready at {HOST}:{port}; Copilot home: {home}", flush=True)
            return subprocess.run([*copilot, *copilot_args], env=copilot_env, check=False).returncode
        finally:
            stop_proxy(process)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="proxy", description=__doc__,
                                     epilog="With no arguments, start the proxy on the default port.")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("configure", help="add models without changing login or defaults")
    setup.add_argument("--providers-file", type=Path, default=providers_path())
    serve = commands.add_parser("start", help="run the authenticated proxy in the foreground")
    probe = commands.add_parser("check", help="read /v1/models without running inference")
    managed = commands.add_parser("launch", help="start a private proxy and launch Copilot in an isolated home",
                                  epilog="Pass Copilot arguments after --, e.g. -- --model litellm/astra.")
    managed.add_argument("--home", type=Path, default=ROOT / ".copilot-local",
                         help="Copilot state directory (default: .copilot-local in the checkout)")
    managed.add_argument("--port", type=int, default=0, help="loopback port (default: automatically selected)")
    for command in (setup, serve, probe, managed):
        command.add_argument("--credentials", type=Path, help="use this file instead of auto-discovery")
    for command in (serve, probe):
        command.add_argument("--existing-proxy-key", type=Path,
                             help="reuse a session's local proxy key file; never create or replace it")
    for command in (setup, serve, probe):
        command.add_argument("--port", type=int, default=4000, help="loopback port (default: 4000)")
    argv = list(sys.argv[1:] if argv is None else argv)
    copilot_args = []
    if argv[:1] == ["launch"] and "--" in argv:
        split = argv.index("--")
        argv, copilot_args = argv[:split], argv[split + 1:]
    args = parser.parse_args(argv or ["start"])
    if not (0 if args.command == "launch" else 1) <= args.port <= 65535:
        parser.error("port must be between 1 and 65535 (0 selects a port for launch)")
    try:
        if args.command == "start":
            return start(args.port, args.credentials, args.existing_proxy_key)
        if args.command == "launch":
            return launch(args.home, args.port, args.credentials, copilot_args)
        if args.command == "configure":
            configure(args.providers_file, args.port, args.credentials)
        else:
            check(args.port, args.existing_proxy_key, args.credentials)
    except (OSError, ValueError, HTTPException, yaml.YAMLError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
