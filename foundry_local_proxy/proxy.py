"""Configure Copilot or Codex, serve LiteLLM on loopback, or check its catalog."""

import argparse
import base64
from collections.abc import Iterator, Set
from contextlib import contextmanager, suppress
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
import time
from typing import Any

import yaml

from . import paths, settings, system_state, telemetry_replay, telemetry_report
from .foundry_deployments import effective_config
from .foundry_models import pinned_model
from .foundry_proxy_server import STATUS_PATH
from .private_files import _reject_links, atomic_write
from .proxy_codex import configure_codex
from .upstream_credentials import (
    BASE_VAR,
    KEY_VAR,
    LEGACY_FILES,
    SAVED_FILE,
    read_credentials,
    responses_endpoint,
    saved_credentials,
    valid_key,
)

HOST = "127.0.0.1"
PROVIDER = "litellm"
STARTUP_TIMEOUT_SECONDS = 60

# Variables that must not leak from this shell into a managed Copilot session.
# Every COPILOT_PROVIDER_* variable is removed as well.
HIDDEN_FROM_COPILOT = {
    "COPILOT_OFFLINE",
    BASE_VAR,
    KEY_VAR,
    "AZURE_API_KEY",
    "FOUNDRY_BASE_URL",
    "LITELLM_MASTER_KEY",
}

# What a Copilot model entry says the model can do. Entries written before a
# profile was known lack these fields; see ``_add_entries``.
CAPABILITY_FIELDS = ("maxPromptTokens", "maxOutputTokens", "capabilities")


# --- Credentials and keys -----------------------------------------------------


def default_key_path() -> Path:
    """Return the client key file that ``start`` creates and reuses."""
    return paths.secrets() / "proxy.key"


def azure_credentials(path: Path | None = None) -> tuple[str, str]:
    """Return the upstream (endpoint, key).

    An explicit file wins, then the environment variables, then the first file
    found in .secrets. Only an explicit file may be a link: naming it is a
    choice, whereas one found in .secrets was not put there by this project.
    """
    data: dict[str, Any] | None
    if path is not None:
        data = read_credentials(path)
    elif BASE_VAR in os.environ or KEY_VAR in os.environ:
        data = {"endpoint": os.getenv(BASE_VAR), "api_key": os.getenv(KEY_VAR)}
    else:
        data = saved_credentials(paths.secrets(), (SAVED_FILE, *LEGACY_FILES))
        if data is None:
            raise FileNotFoundError(
                "No Foundry credentials. Run the credentials helper or set "
                f"{BASE_VAR} and {KEY_VAR} for this process."
            )

    key = data.get("api_key")
    if not valid_key(key):
        raise ValueError(
            "A nonempty Foundry API key and its matching endpoint are required."
        )
    return responses_endpoint(data.get("endpoint")), str(key)


def proxy_key(path: Path, *, create: bool = False) -> str:
    """Read the local client key, generating one first when ``create`` is set."""
    if create and not path.exists():
        # FileExistsError: a concurrent start published its key first.
        with suppress(FileExistsError):
            atomic_write(path, f"sk-{secrets.token_hex(32)}\n", replace=False)

    key = path.read_text(encoding="ascii").strip()
    if not re.fullmatch("sk-(?:[0-9a-f]{48}|[0-9a-f]{64})", key):
        raise ValueError(f"Invalid local proxy key: {path}; refusing to replace it.")
    return key


def key_argv(path: Path) -> list[str]:
    """Codex takes an argument vector; only Copilot needs shell quoting."""
    if os.name != "nt":
        return ["/bin/cat", "--", str(path)]

    # EncodedCommand keeps arbitrary directory names out of cmd.exe expansion.
    literal = str(path).replace("'", "''")
    command = f"[Console]::Write([IO.File]::ReadAllText('{literal}').Trim())"
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        encoded,
    ]


# --- Model catalog ------------------------------------------------------------


def models_for(config: dict[str, Any]) -> dict[str, str]:
    """Map each route name to the Azure model behind it."""
    return {
        entry["model_name"]: entry["model_info"]["base_model"].removeprefix("azure/")
        for entry in config["model_list"]
    }


def catalog(credentials: Path | None = None) -> dict[str, str]:
    """Return the routes the proxy would serve for these credentials."""
    try:
        endpoint, _ = azure_credentials(credentials)
    except PermissionError:
        # A user of the system-wide proxy, who may not read the Azure key.
        endpoint = settings.saved_endpoint()

    config, _ = effective_config(paths.POLICY, paths.state_root(), endpoint)
    return models_for(config)


def base_url(port: int) -> str:
    return f"http://{HOST}:{port}/v1"


def configure(
    path: Path | None,
    port: int,
    credentials: Path | None = None,
    *,
    client: str = "copilot",
    default_model: str | None = None,
    existing_key: Path | None = None,
) -> None:
    key_path = _configured_key_path(existing_key)

    if client == "codex":
        if path is not None:
            raise ValueError("--providers-file is only for Copilot.")
    elif default_model is not None:
        raise ValueError("--default-model requires --client codex.")
    else:
        path = path or providers_path()

    url, key, models = base_url(port), key_argv(key_path), catalog(credentials)
    if path is None:  # Codex, which has no providers file.
        configure_codex(url, key, models, default_model)
    else:
        _merge_providers(path, *provider_entries(url, key, models))


def _configured_key_path(existing_key: Path | None) -> Path:
    """Point clients at the key file the proxy serves with.

    The default key may not exist until the first ``start``. A key file passed
    explicitly must already hold a valid key, so a typo fails here instead of
    on every request. Clients run the read command from any directory, so the
    path must be absolute.
    """
    if existing_key is None:
        return default_key_path()

    path = existing_key.expanduser().absolute()
    proxy_key(path)
    return path


# --- Copilot provider configuration -------------------------------------------


def providers_path() -> Path:
    """Return Copilot's providers.json, honouring its environment overrides."""
    override = os.getenv("COPILOT_PROVIDERS_CONFIG")
    home = os.getenv("COPILOT_HOME") or Path.home() / ".copilot"
    return Path(override or Path(home) / "providers.json").expanduser()


def _capability_fields(model: str) -> dict[str, Any]:
    """What Copilot should know about a model this project deploys.

    Any other model is left to Copilot's own defaults rather than guessed.
    """
    pinned = pinned_model(model)
    if pinned is None or "reasoning_efforts" not in pinned:
        return {}

    supports = {
        "vision": True,
        "toolCalls": True,
        "thinking": True,
        "reasoning_effort": pinned["reasoning_efforts"],
    }
    values = (
        pinned["max_prompt_tokens"],
        pinned["max_output_tokens"],
        {"supports": supports},
    )
    return dict(zip(CAPABILITY_FIELDS, values, strict=True))


def provider_entries(
    url: str, key: list[str], models_by_alias: dict[str, str]
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Build the provider and model entries Copilot needs for this proxy."""
    provider = {
        "name": PROVIDER,
        "type": "openai",
        "baseUrl": url,
        "wireApi": "responses",
        "apiKeyCommand": " ".join(key) if os.name == "nt" else shlex.join(key),
    }

    models = []
    for alias, model in models_by_alias.items():
        entry: dict[str, Any] = {
            "id": alias,
            "provider": PROVIDER,
            "wireModel": alias,
            "modelId": model,
            "name": f"{model} (Foundry: {alias})",
            **_capability_fields(model),
        }
        models.append(entry)

    return provider, models


def _merge_providers(
    path: Path, provider: dict[str, str], models: list[dict[str, Any]]
) -> None:
    """Add this proxy's entries to providers.json, keeping every existing setting."""
    original = path.read_bytes() if path.exists() else None
    document = json.loads(original) if original is not None else {}
    if not isinstance(document, dict):
        raise ValueError("Expected an object in providers.json; file left unchanged.")

    added_providers = _add_entries(
        document, "providers", [provider], identity=("name",), path=path
    )
    added_models = _add_entries(
        document, "models", models, identity=("provider", "id"), path=path
    )

    changed = added_providers or added_models
    if changed:
        if original != (path.read_bytes() if path.exists() else None):
            raise ValueError("Providers file changed during configuration; retry.")

        text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        atomic_write(path, text, replace=original is not None)

    print(f"{'Configured' if changed else 'Already configured'}: {path}")


def _add_entries(
    document: dict[str, Any],
    field: str,
    additions: list[Any],
    *,
    identity: tuple[str, ...],
    path: Path,
) -> bool:
    """Append the missing entries to ``document[field]``.

    Returns whether anything was added. An entry with the same identity but
    different settings is a conflict, and nothing should be written. What a
    model can do is no conflict: an entry that does not say gets the known
    values, and one that does keeps its own.
    """
    entries = document.setdefault(field, [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ValueError(f"Expected a list of objects in {field}; file left unchanged.")

    changed = False
    for addition in additions:
        matches = [
            entry
            for entry in entries
            if all(entry.get(key) == addition[key] for key in identity)
        ]
        if not matches:
            entries.append(addition)
            changed = True
            continue

        expected = addition
        # Accept the display name that earlier versions of this command wrote.
        if field == "models":
            old_name = f"{addition['modelId']} (Foundry)"
            if matches[0].get("name") == old_name:
                expected = dict(addition, name=old_name)

        differs = any(
            matches[0].get(key) != value
            for key, value in expected.items()
            if key not in CAPABILITY_FIELDS
        )
        if len(matches) != 1 or differs:
            raise ValueError(
                f"Conflicting {field} entry for {addition['name']} in {path}. "
                "Resolve it or choose --providers-file; nothing was written."
            )

        for key in CAPABILITY_FIELDS:
            if key in addition and key not in matches[0]:
                matches[0][key] = addition[key]
                changed = True

    return changed


# --- Running the proxy --------------------------------------------------------


def prepare_proxy(
    credentials: Path | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return the LiteLLM configuration and the environment to run it with."""
    endpoint, upstream_key = azure_credentials(credentials)
    config, notes = effective_config(paths.POLICY, paths.state_root(), endpoint)

    for note in notes:
        print(f"Warning: {note}", file=sys.stderr)

    environment = dict(
        os.environ, FOUNDRY_BASE_URL=endpoint, AZURE_API_KEY=upstream_key
    )
    return config, environment


def write_config(directory: str | Path, config: dict[str, Any]) -> Path:
    path = Path(directory) / "litellm.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path


def _set_proxy_runtime(environment: dict[str, str], key: str) -> None:
    environment.update(LITELLM_MASTER_KEY=key, LITELLM_RUST_FIRST="false")
    environment.pop("_LITELLM_GATEWAY_SUPERVISED", None)
    # Only this process may report to systemd.
    environment.pop("NOTIFY_SOCKET", None)


@contextmanager
def _clean_exit_on_sigterm() -> Iterator[None]:
    """Turn SIGTERM into an exception, so that the cleanup still runs.

    That is how systemd and container runtimes stop a service. By default it
    ends this process at once: the worker would keep the port and the upstream
    key, and the runtime directory would stay behind.
    """

    def stop(signum: int, frame: object) -> None:
        # The cleanup is bounded; another request must not cut it short.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(0)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _server_arguments(config_path: Path, port: int) -> list[str]:
    return [
        "--num_workers",
        "1",
        "--config",
        str(config_path),
        "--host",
        HOST,
        "--port",
        str(port),
    ]


def _report_readiness(process: subprocess.Popen[bytes], port: int) -> None:
    """Tell systemd when the proxy accepts connections, if systemd asked.

    A unit of the type "notify" is started only then, so that what depends on
    it, and the person who started it, do not meet a closed port.
    """
    if sys.platform != "win32":
        address = os.environ.get("NOTIFY_SOCKET")
        if not address:
            return

        while process.poll() is None:
            try:
                with socket.create_connection((HOST, port), timeout=1):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            return

        # A leading "@" stands for the null byte of an abstract socket.
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notification:
            notification.sendto(b"READY=1", address)


def start(port: int, credentials: Path | None, existing_key: Path | None = None) -> int:
    """Run LiteLLM in the foreground and return its exit status."""
    config, environment = prepare_proxy(credentials)

    key_path = existing_key or default_key_path()
    _set_proxy_runtime(environment, proxy_key(key_path, create=not existing_key))

    with (
        _clean_exit_on_sigterm(),
        paths.runtime_directory("foundry-proxy-") as directory,
    ):
        command = [
            sys.executable,
            "-m",
            "foundry_local_proxy.foundry_proxy_server",
            *_server_arguments(write_config(directory, config), port),
        ]
        process = subprocess.Popen(command, env=environment, cwd=paths.IMPORT_ROOT)
        try:
            _report_readiness(process, port)
            return process.wait()
        finally:
            stop_proxy(process)


# --- Checking a running proxy -------------------------------------------------


def check_models(
    port: int, token: str, expected: Set[str], *, timeout: float = 10
) -> None:
    """Require the proxy to list exactly the expected models."""
    available = _listed_models(port, token, timeout=timeout)

    if missing := expected - available:
        raise ValueError(f"Missing proxy models: {', '.join(sorted(missing))}")

    if extra := available - expected:
        raise ValueError(
            f"Unexpected proxy models: {', '.join(sorted(extra))}. "
            "Restart the proxy to apply changes."
        )


def _listed_models(port: int, token: str, *, timeout: float) -> set[str]:
    """Read the model IDs from the proxy's /v1/models endpoint."""
    document = _get_json(port, token, "/v1/models", timeout=timeout)

    models = document.get("data") if isinstance(document, dict) else None
    if not isinstance(models, list) or not all(
        isinstance(model, dict) and isinstance(model.get("id"), str) for model in models
    ):
        raise ValueError("Local proxy returned an invalid /v1/models catalog.")

    return {model["id"] for model in models}


def _get_json(port: int, token: str, path: str, *, timeout: float) -> Any:
    """GET a JSON document from the local proxy with the client key."""
    connection = HTTPConnection(HOST, port, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}"}
        connection.request("GET", path, headers=headers)

        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Local proxy returned HTTP {response.status} for {path}.")

        return json.load(response)
    finally:
        connection.close()


def check(
    port: int, existing_key: Path | None = None, credentials: Path | None = None
) -> None:
    expected = catalog(credentials).keys()
    token = proxy_key(existing_key or default_key_path())
    check_models(port, token, expected)
    print(f"Local proxy is ready: {', '.join(sorted(expected))}")


def status(port: int, existing_key: Path | None = None) -> None:
    """Print the running proxy's per-deployment admission state as JSON."""
    token = proxy_key(existing_key or default_key_path())
    document = _get_json(port, token, STATUS_PATH, timeout=10)
    print(json.dumps(document, indent=2))


# --- Launching an isolated Copilot session ------------------------------------


def launch(
    home: Path, port: int, credentials: Path | None, copilot_args: list[str]
) -> int:
    """Run Copilot against a private proxy, using its own Copilot home.

    The proxy, its key and the provider file exist only for this session.
    Returns Copilot's exit status.
    """
    copilot = copilot_command()
    home = _isolated_home(home)

    # Fail on bad credentials or a busy port before creating anything.
    config, proxy_environment = prepare_proxy(credentials)
    models_by_alias = models_for(config)
    port = launch_port(port)

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_links(home)

    with (
        _clean_exit_on_sigterm(),
        TemporaryDirectory(prefix="foundry-session-", dir=home) as directory,
    ):
        runtime = Path(directory)
        key_path = runtime / "proxy.key"
        token = proxy_key(key_path, create=True)
        config_path = write_config(runtime, config)

        provider, models = provider_entries(
            base_url(port), key_argv(key_path), models_by_alias
        )
        providers_file = runtime / "providers.json"
        document = {"providers": [provider], "models": models}
        atomic_write(providers_file, json.dumps(document) + "\n")

        _set_proxy_runtime(proxy_environment, token)
        process = _spawn_proxy(config_path, port, proxy_environment)

        try:
            wait_for_proxy(process, port, token, models_by_alias.keys())
            print(f"LiteLLM ready at {HOST}:{port}; Copilot home: {home}", flush=True)

            result = subprocess.run(
                [*copilot, *copilot_args],
                env=_copilot_environment(home, providers_file),
                check=False,
            )
            return result.returncode
        finally:
            stop_proxy(process)


def copilot_command() -> list[str]:
    """Find Copilot CLI, avoiding the npm batch shim on Windows."""
    name = "copilot.exe" if os.name == "nt" else "copilot"
    if executable := shutil.which(name):
        return [executable]

    if os.name == "nt" and (shim := shutil.which("copilot.cmd")):
        return _npm_command(Path(shim).parent)

    raise ValueError("GitHub Copilot CLI was not found. Install it before launching.")


def _npm_command(directory: Path) -> list[str]:
    """Run the npm entry point with Node.js directly.

    Going through the shim would let cmd.exe reinterpret Copilot's arguments.
    """
    loader = directory / "node_modules" / "@github" / "copilot" / "npm-loader.js"
    node = directory / "node.exe"
    executable = str(node) if node.is_file() else shutil.which("node.exe")

    if not executable or not loader.is_file():
        raise ValueError(
            "The Copilot npm shim was found, but Node.js or the Copilot npm "
            "loader is missing."
        )
    return [executable, str(loader)]


def _isolated_home(home: Path) -> Path:
    """Return the absolute session home, which must not be Copilot's default."""
    home = Path(os.path.abspath(home.expanduser()))

    if home.resolve() == (Path.home() / ".copilot").resolve():
        raise ValueError("Choose an isolated Copilot home, not the default ~/.copilot.")

    _reject_links(home)
    return home


def _copilot_environment(home: Path, providers_file: Path) -> dict[str, str]:
    """Point Copilot at the session's files and hide unrelated settings."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("COPILOT_PROVIDER_") and name not in HIDDEN_FROM_COPILOT
    }
    environment.update(
        COPILOT_HOME=str(home), COPILOT_PROVIDERS_CONFIG=str(providers_file)
    )
    return environment


def launch_port(port: int) -> int:
    """Check that the port is free; 0 picks one. Returns the port to use."""
    with socket.socket() as server:
        # sys.platform, not os.name, so that mypy can follow the branch.
        if sys.platform == "win32":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            server.bind((HOST, port))
        except OSError as error:
            raise ValueError(
                f"Cannot bind the managed proxy to {HOST}:{port}: {error}"
            ) from None

        bound_port: int = server.getsockname()[1]
        return bound_port


def _spawn_proxy(
    config_path: Path, port: int, environment: dict[str, str]
) -> subprocess.Popen[bytes]:
    """Start a silent LiteLLM process in its own process group."""
    command = [sys.executable, "-m", "foundry_local_proxy.foundry_proxy_server"]
    new_group = 0

    if sys.platform == "win32":
        new_group = subprocess.CREATE_NEW_PROCESS_GROUP
        # Bypass the venv redirector but still process its site-packages .pth
        # files (e.g. pywin32).
        bootstrap = (
            "import site, sys; site.addsitedir(sys.argv.pop(1)); "
            "from foundry_local_proxy.foundry_proxy_server import main; main()"
        )
        command = [
            sys._base_executable,  # type: ignore[attr-defined]
            "-c",
            bootstrap,
            sysconfig.get_path("purelib"),
        ]

    return subprocess.Popen(
        [*command, *_server_arguments(config_path, port)],
        env=environment,
        cwd=paths.IMPORT_ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        start_new_session=sys.platform != "win32",
        creationflags=new_group,
    )


def wait_for_proxy(
    process: subprocess.Popen[bytes], port: int, token: str, expected: Set[str]
) -> None:
    """Poll until the proxy lists its models, exits, or takes too long."""
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS

    while time.monotonic() < deadline:
        if (code := process.poll()) is not None:
            raise ValueError(
                f"The managed LiteLLM process exited with status {code} "
                "before it was ready."
            )

        try:
            check_models(port, token, expected, timeout=1)
            return
        except OSError, HTTPException:
            time.sleep(0.2)

    raise ValueError(
        "The managed LiteLLM process was not ready after "
        f"{STARTUP_TIMEOUT_SECONDS} seconds."
    )


def stop_proxy(process: subprocess.Popen[bytes]) -> None:
    """Terminate the proxy, killing it if it has not exited after 5 seconds."""
    if process.poll() is not None:
        return

    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


# --- Command line -------------------------------------------------------------


def command_help(program: str) -> dict[str, str]:
    """Return each command with its one-line description."""
    return paths.command_help(_parser(program))


def _parser(program: str = "proxy") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=program,
        description=__doc__,
        epilog="With no arguments, start the proxy on the default port.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    telemetry_report.register(commands)
    telemetry_replay.register(commands)

    setup = commands.add_parser(
        "configure", help="add models without changing login or defaults"
    )
    setup.add_argument("--client", choices=("copilot", "codex"), default="copilot")
    setup.add_argument(
        "--providers-file", type=Path, help="Copilot providers.json path"
    )
    setup.add_argument("--default-model", help="deployment alias for the Codex profile")

    serve = commands.add_parser(
        "start", help="run the authenticated proxy in the foreground"
    )
    probe = commands.add_parser(
        "check", help="read /v1/models without running inference"
    )
    report = commands.add_parser(
        "status", help="show each deployment's rate-limit budget and queue"
    )

    managed = commands.add_parser(
        "launch",
        help="start a private proxy and launch Copilot in an isolated home",
        epilog="Pass Copilot arguments after --, e.g. -- --model litellm/astra.",
    )
    managed.add_argument(
        "--home",
        type=Path,
        help="Copilot state directory (default: .copilot-local in the state directory)",
    )
    managed.add_argument(
        "--port",
        type=int,
        default=0,
        help="loopback port (default: automatically selected)",
    )

    # Options shared between commands. Their order here is their order in --help.
    for command in (setup, serve, probe, managed):
        command.add_argument(
            "--credentials", type=Path, help="use this file instead of auto-discovery"
        )
    for command in (setup, serve, probe, report):
        command.add_argument(
            "--existing-proxy-key",
            type=Path,
            help="reuse a session's local proxy key file; never create or replace it",
        )
    for command in (setup, serve, probe, report):
        command.add_argument(
            "--port",
            type=int,
            help=(
                "loopback port (default: the one saved by "
                f"'foundry-local-proxy setup', or {settings.DEFAULT_PORT})"
            ),
        )
    for command in commands.choices.values():
        paths.add_state_argument(command)
    paths.add_runtime_argument(serve)

    return parser


def _explain(error: Exception, command: str) -> str:
    """Describe an error, with the way to get access that a user lacks."""
    if isinstance(error, PermissionError) and system_state.in_use():
        return system_state.use_advice(command)
    return str(error)


def main(argv: list[str] | None = None, *, program: str = "proxy") -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # Everything after "launch ... --" belongs to Copilot, not to this parser.
    copilot_args: list[str] = []
    if argv[:1] == ["launch"] and "--" in argv:
        split = argv.index("--")
        argv, copilot_args = argv[:split], argv[split + 1 :]

    parser = _parser(program)
    args = parser.parse_args(argv or ["start"])

    try:
        paths.apply_arguments(args)
        if getattr(args, "port", 0) is None:
            args.port = settings.saved_port()
    except (OSError, ValueError) as error:
        parser.error(_explain(error, args.command))

    lowest_port = 0 if args.command == "launch" else 1
    if hasattr(args, "port") and not lowest_port <= args.port <= 65535:
        parser.error("port must be between 1 and 65535 (0 selects a port for launch)")

    try:
        if hasattr(args, "func"):
            return int(args.func(args))
        if args.command == "start":
            return start(args.port, args.credentials, args.existing_proxy_key)
        if args.command == "launch":
            home = args.home or paths.state_root() / ".copilot-local"
            return launch(home, args.port, args.credentials, copilot_args)

        if args.command == "configure":
            configure(
                args.providers_file,
                args.port,
                args.credentials,
                client=args.client,
                default_model=args.default_model,
                existing_key=args.existing_proxy_key,
            )
        elif args.command == "status":
            status(args.port, args.existing_proxy_key)
        else:
            check(args.port, args.existing_proxy_key, args.credentials)
    except (OSError, ValueError, HTTPException, yaml.YAMLError) as error:
        print(f"Error: {_explain(error, args.command)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
