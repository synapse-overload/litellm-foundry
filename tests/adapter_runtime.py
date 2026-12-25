"""Run alone: LiteLLM lifespan changes process-wide hooks and caches."""

import argparse
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def restrict_network(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        host = args[1][0] if event == "socket.connect" else args[0]
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise OSError("Only loopback is available to the runtime probe")


def pending():
    return asyncio.all_tasks() - {asyncio.current_task()}


def names(tasks):
    return dict(
        Counter(getattr(task.get_coro(), "__qualname__", "other") for task in tasks)
    )


async def benchmark(client, headers, upstream, handler, router):
    """Measure hot synthetic requests separately from instrumented allocations."""
    from statistics import median
    from time import perf_counter, process_time
    import tracemalloc

    model = "runtime-benchmark"
    deployment = handler.deployment_for(model, router)
    rows = []
    loop = asyncio.get_running_loop()

    async def heartbeat(delays):
        while True:
            start = loop.time()
            await asyncio.sleep(0.001)
            delays.append(max(0, (loop.time() - start - 0.001) * 1000))

    async def sample(size):
        body = {"model": model, "input": "one two " * (size // 8)}

        async def exchange():
            before = len(upstream.bodies)
            response = await client.post("/v1/responses", headers=headers, json=body)
            response.raise_for_status()
            if len(upstream.bodies) != before + 1:
                raise RuntimeError("Unexpected benchmark send count")
            upstream.bodies.pop()

        async def count():
            measure = await handler.measure(body, deployment, handler.clock.now() + 10)
            if not measure.tokenized:
                raise RuntimeError("Benchmark requires bundled tokenizer")

        async def serialize():
            json.dumps(body).encode()

        for label, work in (
            ("count", count),
            ("serialize", serialize),
            ("proxy", exchange),
        ):
            for _ in range(3):
                await work()
            durations = []
            gaps: list[float] = []
            async with asyncio.TaskGroup() as group:
                timer = group.create_task(heartbeat(gaps))
                await asyncio.sleep(0)
                cpu_start = process_time()
                for _ in range(12):
                    started = perf_counter()
                    await work()
                    durations.append(1000 * (perf_counter() - started))
                    await asyncio.sleep(0.002)
                cpu = (process_time() - cpu_start) * 1000 / len(durations)
                timer.cancel()
            peaks = []
            for _ in range(3):
                tracemalloc.start()
                try:
                    await work()
                    peaks.append(tracemalloc.get_traced_memory()[1])
                finally:
                    tracemalloc.stop()
            peak = median(peaks)
            rows.append(
                {
                    "bytes": size,
                    "work": label,
                    "median_ms": round(median(durations), 3),
                    "mean_cpu_ms": round(cpu, 3),
                    "peak_bytes": peak,
                    "max_lag_ms": round(max(gaps), 3),
                }
            )

    for size in (1024, 65536):
        await sample(size)
    return rows


async def probe(root, measure):
    import httpx
    import litellm
    from litellm.proxy import common_request_processing
    from litellm.proxy import proxy_server as server
    from litellm.responses import streaming_iterator

    from foundry_local_proxy import foundry_backoff as backoff
    from foundry_local_proxy import (
        foundry_proxy_server,
        foundry_redirects,
        foundry_websockets,
        paths,
        proxy,
    )
    from foundry_local_proxy.foundry_deployments import effective_config, save_snapshot
    from tests.test_foundry_routes import LoopbackAzure, rate_limits

    upstream = LoopbackAzure()
    try:
        name = "runtime-test"
        backup = "runtime-backup"
        models = [name, backup]
        if measure:
            models.append("runtime-benchmark")
        for model in models:
            upstream.headers[model] = (
                {} if model == "runtime-benchmark" else rate_limits(100_000, 99_975)
            )
            upstream.usage[model] = (25, 7)
        endpoint = "https://synthetic.openai.azure.com/openai/v1"
        save_snapshot(
            root,
            endpoint,
            "synthetic",
            {
                model: {
                    "name": model,
                    "state": "Succeeded",
                    "model": "gpt-5",
                    "responses": True,
                    "format": "OpenAI",
                    "limits": {"tpm": 2_000_000, "rpm": 6000}
                    if model == "runtime-benchmark"
                    else {"tpm": 100_000, "rpm": 600},
                }
                for model in models
            },
        )
        config, _ = effective_config(paths.POLICY, root, endpoint)
        os.environ.update(
            CONFIG_FILE_PATH=str(proxy.write_config(root, config)),
            FOUNDRY_BASE_URL=upstream.url,
            AZURE_API_KEY="test-only",
        )
        foundry_proxy_server.configure_logging()
        foundry_redirects.install()
        foundry_websockets.install(server.app)
        backoff.handler.token_counter()
        foundry_proxy_server.install_status_route()
        common_request_processing.route_request = backoff.with_backoff(
            common_request_processing.route_request
        )
        streaming_iterator._estimate_usage_safely = backoff.with_estimate_mark(
            streaming_iterator._estimate_usage_safely
        )
        before = pending()
        summary: dict[str, object] = {"before": names(before)}
        async with server.proxy_startup_event(server.app):
            router = server.llm_router
            assert router is not None
            session = server.shared_aiohttp_session
            summary["router"] = {
                k: getattr(router, k, None)
                for k in (
                    "num_retries",
                    "enable_pre_call_checks",
                    "cache_responses",
                    "allowed_fails",
                    "cooldown_time",
                    "timeout",
                    "stream_timeout",
                    "routing_strategy",
                    "max_fallbacks",
                    "client_ttl",
                    "enable_health_check_routing",
                    "enable_weighted_failover",
                    "enable_mid_stream_fallback_continuation",
                )
            }
            policy = router.retry_policy
            summary["retries"] = {
                "router_budget": router.num_retries,
                "policy": policy.model_dump() if policy is not None else None,
                "group_policy": router.model_group_retry_policy or None,
                "fallbacks": [
                    router.fallbacks,
                    router.context_window_fallbacks,
                    router.content_policy_fallbacks,
                ],
                "route_budgets": {
                    entry["model_name"]: entry["litellm_params"].get("num_retries")
                    for entry in router.get_model_list() or []
                },
            }
            summary["callbacks"] = [type(h).__name__ for h in litellm.callbacks]
            summary["message_logging_off"] = litellm.turn_off_message_logging
            summary["health_checks"] = server.use_background_health_checks
            summary["refresh_seconds"] = server.MODEL_INFO_REFRESH_SECONDS
            summary["database"] = server.prisma_client is not None
            summary["drop_params"] = litellm.drop_params
            summary["disconnect"] = server.general_settings.get("cancel_on_disconnect")
            summary["answer_cache"] = litellm.cache is not None
            startup = pending() - before
            summary["startup"] = names(startup)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app),
                base_url="http://127.0.0.1",
            ) as client:
                headers = {
                    "Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"]
                }
                async with asyncio.timeout(10):
                    result = await client.post(
                        "/v1/responses",
                        headers=headers,
                        json={
                            "model": name,
                            "input": "runtime fixture",
                            "stream": True,
                        },
                    )
                    summary["status"] = result.status_code
                    summary["sends"] = len(upstream.bodies)
                    controller = backoff.handler.controller
                    while controller.reservations:
                        await asyncio.sleep(0.01)
                    summary["settled"] = controller.deployments[name].counters[
                        "settled_success"
                    ]
                    summary["after_stream"] = names(pending() - before)
                    admitted = controller.deployments[name].counters["admitted"]
                    controls: dict[str, dict[str, object]] = {}
                    # A request may try to bring LiteLLM's retries and fallbacks
                    # back; none may reach the router or a second target.
                    for label, extra, request_headers in (
                        (
                            "fallback",
                            {"num_retries": 0, "fallbacks": [{name: [backup]}]},
                            {},
                        ),
                        ("budget", {"num_retries": 5}, {}),
                        ("header", {}, {"x-litellm-num-retries": "5"}),
                        (
                            "override",
                            {
                                "router_settings_override": {
                                    "num_retries": 5,
                                    "fallbacks": [{name: [backup]}],
                                }
                            },
                            {},
                        ),
                    ):
                        sent = len(upstream.bodies)
                        upstream.failures[name] = [500] * 4
                        failed = await client.post(
                            "/v1/responses",
                            headers={**headers, **request_headers},
                            json={
                                "model": name,
                                "input": "audit-synthetic-body-marker",
                                **extra,
                            },
                        )
                        controls[label] = {
                            "status": failed.status_code,
                            "targets": [b["model"] for b in upstream.bodies[sent:]],
                        }
                    summary["controls"] = controls
                    summary["controls_admissions"] = (
                        controller.deployments[name].counters["admitted"] - admitted
                    )
                    summary["backup_admitted"] = backup in controller.deployments
                    # A 503 before any stream is the controller's to resend, once.
                    upstream.failures[name] = [503]
                    upstream.headers[name] = {"retry-after-ms": "10"}
                    sent = len(upstream.bodies)
                    recovered = await client.post(
                        "/v1/responses",
                        headers=headers,
                        json={"model": name, "input": "audit-synthetic-503"},
                    )
                    summary["unavailable"] = {
                        "status": recovered.status_code,
                        "sends": len(upstream.bodies) - sent,
                        "retries_503": controller.deployments[name].counters[
                            "retries_503"
                        ],
                    }
                if measure:
                    async with asyncio.timeout(45):
                        summary["benchmark"] = await benchmark(
                            client, headers, upstream, backoff.handler, router
                        )
        await asyncio.sleep(0.25)
        survivors = pending() - before
        summary["after_shutdown"] = names(survivors)
        summary["same_startup_tasks"] = names(survivors & startup)
        summary["cancelling"] = names(t for t in survivors if t.cancelling())
        summary["suspended_at"] = sorted(
            f"{Path(frame.f_code.co_filename).name}:{frame.f_lineno}"
            for task in survivors
            for frame in task.get_stack(limit=1)
        )
        summary["pool_closed"] = session.closed if session is not None else None
        return summary, survivors
    finally:
        upstream.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", action="store_true")
    args = parser.parse_args()
    sys.addaudithook(restrict_network)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        keep = {
            "SYSTEMROOT",
            "WINDIR",
            "TMP",
            "TEMP",
            "PATH",
            "PATHEXT",
            "COMSPEC",
            "LANG",
            "LOCALAPPDATA",
        }
        for key in list(os.environ):
            if key.upper() not in keep:
                del os.environ[key]
        os.environ.update(
            HOME=directory,
            USERPROFILE=directory,
            LITELLM_LOCAL_MODEL_COST_MAP="True",
            LITELLM_RUST_FIRST="false",
            NO_PROXY="127.0.0.1,localhost",
            LITELLM_MASTER_KEY="sk-synthetic-runtime-only",
        )
        original = Path.cwd()
        try:
            os.chdir(root)
            summary, survivors = asyncio.run(probe(root, args.benchmark))
            summary["cancelled_by_runner"] = names(
                t for t in survivors if t.cancelled()
            )
            print("OBSERVATIONS", json.dumps(summary, sort_keys=True))
            if (
                summary["status"],
                summary["sends"],
                summary["settled"],
                summary["pool_closed"],
            ) != (200, 1, 1, True) or not all(t.done() for t in survivors):
                raise RuntimeError("Unexpected proxy lifecycle result")
            if (
                summary["controls_admissions"],
                summary["backup_admitted"],
                [
                    (c["status"], len(c["targets"]))
                    for c in summary["controls"].values()
                ],
                summary["unavailable"],
            ) != (
                4,
                False,
                [(500, 1)] * 4,
                {"status": 200, "sends": 2, "retries_503": 1},
            ):
                raise RuntimeError("A retry or fallback bypassed the controller")
        finally:
            os.chdir(original)


if __name__ == "__main__":
    main()
