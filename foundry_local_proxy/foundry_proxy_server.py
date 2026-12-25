"""Start the pinned LiteLLM server with Foundry admission control.

The admission controller keeps its accounting in this process, so the server
always runs one worker. Extra workers would each admit against the full budget.
"""

import logging
import os
import signal
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import click

STATUS_PATH = "/foundry/admission"
LOG_LEVEL_VARIABLE = "FOUNDRY_ADMISSION_LOG_LEVEL"


WORKER_OPTION = "--num_workers"


def single_worker_arguments(arguments: list[str]) -> list[str]:
    """Return the arguments with exactly one worker, or raise ValueError.

    Every occurrence of the option is checked, because the last one wins. What
    follows ``--`` is not an option, so the addition goes before it.
    """
    end = arguments.index("--") if "--" in arguments else len(arguments)
    options, rest = arguments[:end], arguments[end:]

    found = False
    for index, argument in enumerate(options):
        if argument == WORKER_OPTION:
            value = options[index + 1] if index + 1 < len(options) else ""
        elif argument.startswith(f"{WORKER_OPTION}="):
            value = argument.partition("=")[2]
        else:
            continue

        if value != "1":
            raise ValueError(
                "The Foundry proxy keeps its rate-limit accounting in one process; "
                "--num_workers must be 1."
            )
        found = True

    return [*options, *([] if found else [WORKER_OPTION, "1"]), *rest]


def check_single_worker(command: "click.Command", arguments: list[str]) -> None:
    """Raise ValueError unless LiteLLM's own parser resolves to one worker.

    This is the value the server will use, whatever way of writing an option
    the check above does not know about.
    """
    # Resilient parsing skips --help and --version, which the real run handles.
    context = command.make_context("litellm", [*arguments], resilient_parsing=True)
    workers = context.params.get("num_workers")
    if workers != 1:
        raise ValueError(
            f"LiteLLM would start {workers} workers; the Foundry proxy needs exactly 1."
        )


def configure_logging() -> None:
    """Send admission events to stderr; WARNING unless the variable says otherwise.

    Events contain counts and codes only, never request contents or keys.
    """
    level_name = os.getenv(LOG_LEVEL_VARIABLE, "WARNING").upper()
    level = logging.getLevelNamesMapping().get(level_name, logging.WARNING)

    logger = logging.getLogger("foundry.admission")
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s foundry.admission %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def install_status_route() -> None:
    """Serve the admission snapshot, behind the proxy's own key check."""
    from fastapi import Depends
    from litellm.proxy import proxy_server
    from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

    from foundry_local_proxy.foundry_backoff import admission_status

    app = proxy_server.app
    app.add_api_route(
        STATUS_PATH,
        admission_status,
        methods=["GET"],
        dependencies=[Depends(user_api_key_auth)],
        include_in_schema=False,
    )
    # LiteLLM registers catch-all routes; ours must be matched first.
    app.router.routes.insert(0, app.router.routes.pop())


def flush_telemetry(signum: int, frame: object) -> None:
    """Write the last telemetry records, then let the signal end the process.

    uvicorn shuts down on SIGTERM and then raises it again. By default that ends
    the process at once, before ``main`` can stop the writer.
    """
    from foundry_local_proxy import telemetry_writer

    # Stopping is bounded. A second signal must not enter it again, because the
    # writer's lock would then wait for this same thread.
    signal.signal(signum, signal.SIG_IGN)
    telemetry_writer.stop()
    signal.signal(signum, signal.SIG_DFL)
    signal.raise_signal(signum)


def main() -> None:
    try:
        sys.argv[1:] = single_worker_arguments(sys.argv[1:])
    except ValueError as error:
        sys.exit(f"Error: {error}")

    from litellm.proxy import common_request_processing, proxy_server
    from litellm.proxy.proxy_cli import run_server
    from litellm.responses import streaming_iterator

    from foundry_local_proxy import foundry_redirects, foundry_websockets
    from foundry_local_proxy.foundry_backoff import (
        handler,
        with_backoff,
        with_estimate_mark,
    )

    try:
        check_single_worker(run_server, sys.argv[1:])
    except ValueError as error:
        sys.exit(f"Error: {error}")

    configure_logging()
    # Azure's api-key must never follow a redirect to another origin. This
    # raises if httpx or websockets changed, so an upgrade cannot silently lose
    # the guard. WebSocket clients are refused: admission covers HTTP only.
    try:
        foundry_redirects.install()
        foundry_websockets.install(proxy_server.app)
    except RuntimeError as error:
        sys.exit(f"Error: {error}")
    # Load the tokenizer now rather than inside the first request.
    handler.token_counter()
    install_status_route()
    common_request_processing.route_request = with_backoff(
        common_request_processing.route_request
    )
    # Private to LiteLLM, but the version is pinned, and starting without it
    # after an upgrade would silently take estimates for Azure's counts.
    streaming_iterator._estimate_usage_safely = with_estimate_mark(
        streaming_iterator._estimate_usage_safely
    )
    from foundry_local_proxy import telemetry_writer

    telemetry_writer.start()
    signal.signal(signal.SIGTERM, flush_telemetry)
    try:
        run_server()
    finally:
        # From here on flush_telemetry must not interrupt stop, which it calls too.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        telemetry_writer.stop()


if __name__ == "__main__":
    main()
