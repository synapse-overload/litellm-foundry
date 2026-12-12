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
import subprocess
import sys
from urllib.parse import urlsplit

import yaml

if __package__:
    from .private_files import atomic_write
else:
    from private_files import atomic_write


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "litellm.yaml"
SECRETS = ROOT / ".secrets"
PROXY_KEY = SECRETS / "proxy.key"
HOST = "127.0.0.1"
PROVIDER = "litellm"
BASE_VAR = "AZURE_OPENAI_BASE_URL"
KEY_VAR = "AZURE_OPENAI_API_KEY"


def catalog():
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    entries = config.get("model_list") if isinstance(config, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"Expected a nonempty model_list in {CONFIG}.")
    models = {}
    for entry in entries:
        info = entry.get("model_info") if isinstance(entry, dict) else None
        model = info.get("base_model") if isinstance(info, dict) else None
        alias = entry.get("model_name") if isinstance(entry, dict) else None
        if not isinstance(alias, str) or not alias or not isinstance(model, str) or not model:
            raise ValueError(f"Each entry in {CONFIG} needs model_name and model_info.base_model.")
        if alias in models:
            raise ValueError(f"Duplicate model_name in {CONFIG}: {alias}")
        models[alias] = model.removeprefix("azure/")
    return models


def legacy_pair(path):
    # Read only the two literal assignments emitted by the former helpers. Never
    # source a shell script: the existing credential should also work on Linux.
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if path.suffix == ".ps1":
            match = re.fullmatch(r"\s*\$env:(\w+)\s*=\s*'((?:[^']|'')*)'\s*", line)
            if match and match[1] in (BASE_VAR, KEY_VAR):
                values[match[1]] = match[2].replace("''", "'")
        elif line.startswith((f"export {BASE_VAR}=", f"export {KEY_VAR}=")):
            words = shlex.split(line)
            if len(words) == 2:
                name, _, value = words[1].partition("=")
                values[name] = value
    return values.get(BASE_VAR), values.get(KEY_VAR)


def azure_credentials(path=None):
    if path is None and (BASE_VAR in os.environ or KEY_VAR in os.environ):
        endpoint, key = os.getenv(BASE_VAR), os.getenv(KEY_VAR)
    else:
        if path is None:
            candidates = [SECRETS / name for name in
                          ("foundry.json", "foundry.env.ps1", "foundry.env.sh")]
            path = next((candidate for candidate in candidates if candidate.is_file()), None)
            if path is None:
                raise ValueError("No Foundry credentials. Run the credentials helper or set "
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
    url = urlsplit(endpoint) if isinstance(endpoint, str) else None
    if (not url or url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or url.path.rstrip("/") not in ("", "/openai/v1")):
        raise ValueError("Expected an HTTPS Foundry resource URL, optionally ending in /openai/v1.")
    return f"https://{url.netloc}/openai/v1", key


def proxy_key(path, *, create=False):
    if create and not path.exists():
        try:
            atomic_write(path, f"sk-{secrets.token_hex(32)}\n", replace=False)
        except FileExistsError:
            pass  # A concurrent start published its key first.
    key = path.read_text(encoding="ascii").strip()
    if not re.fullmatch("sk-[0-9a-f]{64}", key):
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


def configure(path, port):
    original = path.read_bytes() if path.exists() else None
    doc = json.loads(original) if original is not None else {}
    if not isinstance(doc, dict):
        raise ValueError("Expected an object in providers.json; file left unchanged.")
    provider = {"name": PROVIDER, "type": "openai", "baseUrl": f"http://{HOST}:{port}/v1",
                "wireApi": "responses", "apiKeyCommand": key_command(PROXY_KEY)}
    models = [{"id": alias, "provider": PROVIDER, "wireModel": alias, "modelId": model,
               "name": f"{model} (Foundry)"} for alias, model in catalog().items()]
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
            elif len(matches) != 1 or any(matches[0].get(k) != v for k, v in addition.items()):
                raise ValueError(f"Conflicting {field} entry for {addition['name']} in {path}. "
                                 "Resolve it or choose --providers-file; nothing was written.")
    if changed:
        if original != (path.read_bytes() if path.exists() else None):
            raise ValueError("Providers file changed during configuration; retry.")
        atomic_write(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                     replace=original is not None)
    print(f"{'Configured' if changed else 'Already configured'}: {path}")


def start(port, credentials):
    endpoint, upstream_key = azure_credentials(credentials)
    executable = shutil.which("litellm", path=str(Path(sys.executable).parent))
    if not executable:
        raise ValueError("LiteLLM not found next to Python. Use uv run --locked.")
    env = dict(os.environ, FOUNDRY_BASE_URL=endpoint, AZURE_API_KEY=upstream_key,
               LITELLM_MASTER_KEY=proxy_key(PROXY_KEY, create=True))
    result = subprocess.run([executable, "--config", str(CONFIG), "--host", HOST,
                             "--port", str(port)], env=env, cwd=ROOT, check=False)
    return result.returncode


def check(port):
    connection = HTTPConnection(HOST, port, timeout=10)
    try:
        connection.request("GET", "/v1/models",
                           headers={"Authorization": f"Bearer {proxy_key(PROXY_KEY)}"})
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
    missing = catalog().keys() - available
    if missing:
        raise ValueError(f"Missing proxy models: {', '.join(sorted(missing))}")
    print(f"Local proxy is ready: {', '.join(sorted(available))}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("configure", help="add models without changing login or defaults")
    setup.add_argument("--providers-file", type=Path, default=providers_path())
    serve = commands.add_parser("start", help="run the authenticated proxy in the foreground")
    serve.add_argument("--credentials", type=Path, help="use this file instead of auto-discovery")
    probe = commands.add_parser("check", help="read /v1/models without running inference")
    for command in (setup, serve, probe):
        command.add_argument("--port", type=int, default=4000, help="loopback port (default: 4000)")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        if args.command == "start":
            return start(args.port, args.credentials)
        if args.command == "configure":
            configure(args.providers_file, args.port)
        else:
            check(args.port)
    except (OSError, ValueError, HTTPException, yaml.YAMLError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
