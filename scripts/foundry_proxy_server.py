"""Start the pinned LiteLLM server with Foundry admission control.

The admission controller keeps its accounting in this process, so the server
always runs one worker. Extra workers would each admit against the full budget.
"""

import logging
import os
import sys

STATUS_PATH = "/foundry/admission"
LOG_LEVEL_VARIABLE = "FOUNDRY_ADMISSION_LOG_LEVEL"


def single_worker_arguments(arguments: list[str]) -> list[str]:
    """Return the arguments with exactly one worker, or raise ValueError."""
    result = list(arguments)

    for index, argument in enumerate(result):
        if argument == "--num_workers":
            value = result[index + 1] if index + 1 < len(result) else ""
        elif argument.startswith("--num_workers="):
            value = argument.partition("=")[2]
        else:
            continue

        if value != "1":
            raise ValueError(
                "The Foundry proxy keeps its rate-limit accounting in one process; "
                "--num_workers must be 1."
            )
        return result

    return [*result, "--num_workers", "1"]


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

    from scripts.foundry_backoff import admission_status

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


def main() -> None:
    try:
        sys.argv[1:] = single_worker_arguments(sys.argv[1:])
    except ValueError as error:
        sys.exit(f"Error: {error}")

    from litellm.proxy import common_request_processing
    from litellm.proxy.proxy_cli import run_server

    from scripts.foundry_backoff import handler, with_backoff

    configure_logging()
    # Load the tokenizer now rather than inside the first request.
    handler.token_counter()
    install_status_route()
    common_request_processing.route_request = with_backoff(
        common_request_processing.route_request
    )
    run_server()


if __name__ == "__main__":
    main()
