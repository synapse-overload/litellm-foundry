"""Start the pinned LiteLLM server with local inference backoff."""


def main() -> None:
    from litellm.proxy import common_request_processing
    from litellm.proxy.proxy_cli import run_server

    from scripts.foundry_backoff import with_backoff

    common_request_processing.route_request = with_backoff(
        common_request_processing.route_request
    )
    run_server()


if __name__ == "__main__":
    main()
