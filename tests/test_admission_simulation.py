"""A deterministic load simulation: does admission avoid 429s without waste?

A fake Azure deployment enforces a sliding 60-second token window. It counts a
request's input when the request arrives and its output when the response
completes, and it reports accurate ``x-ratelimit-*`` headers. Six agent
sessions keep it saturated for ten simulated minutes, once through the
admission controller and once through a model of the previous wrapper.
"""

import asyncio
from functools import partial
import math
import random
import unittest
from unittest.mock import patch

import httpx

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    import litellm

    from foundry_local_proxy import foundry_backoff as backoff
    from foundry_local_proxy.foundry_admission import AdmissionSettings

from tests.fakes import FakeClock

TPM = 100_000
RPM = 600
SESSIONS = 6
DURATION = 600.0  # seconds
GENERATION_SECONDS = 4.0
STEP = 0.25


def workload(session: int, turn: int) -> tuple[int, int]:
    """Actual (input, output) tokens of one agent turn; deterministic.

    The input grows with the conversation, as an agent's history does.
    """
    input_tokens = 6_000 + 400 * (turn % 25) + 1_000 * session
    output_tokens = 600 + 150 * ((session + turn) % 7)
    return input_tokens, output_tokens


class FakeAzure:
    """One deployment with a sliding-window TPM limit."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.counted: list[tuple[float, int]] = []
        self.throttled = 0
        self.served_tokens = 0

    def used(self) -> int:
        now = self.clock.now()
        self.counted = [(t, n) for t, n in self.counted if t > now - 60]
        return sum(n for _, n in self.counted)

    async def other_client(self, tokens_per_second: int) -> None:
        """Another client using the same deployment, invisible to the proxy."""
        while True:
            self.counted.append((self.clock.now(), tokens_per_second))
            await self.clock.sleep(1.0)

    def headers(self) -> dict[str, str]:
        return {
            "x-ratelimit-limit-tokens": str(TPM),
            "x-ratelimit-remaining-tokens": str(max(0, TPM - self.used())),
            "x-ratelimit-limit-requests": str(RPM),
        }

    async def call(self, input_tokens: int, output_tokens: int) -> object:
        if self.used() + input_tokens > TPM:
            self.throttled += 1
            raise litellm.RateLimitError(
                "Requests have exceeded token rate limit",
                "azure",
                "astra",
                response=httpx.Response(
                    429,
                    request=httpx.Request("POST", "https://azure.example/"),
                    headers={**self.headers(), "retry-after-ms": "2000"},
                ),
            )

        self.counted.append((self.clock.now(), input_tokens))
        headers = self.headers()
        await self.clock.sleep(GENERATION_SECONDS)
        self.counted.append((self.clock.now(), output_tokens))
        self.served_tokens += input_tokens + output_tokens
        return Response(input_tokens, output_tokens, headers)


class Response:
    def __init__(self, input_tokens: int, output_tokens: int, headers) -> None:
        self.id = None
        self.usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
        self._hidden_params = {
            "additional_headers": {f"llm_provider-{k}": v for k, v in headers.items()}
        }


def body(session: int, input_tokens: int) -> dict[str, object]:
    """A request whose text the tokenizer counts at 80% of what Azure bills.

    Each session names its conversation with ``prompt_cache_key``, as the
    Responses API allows, so the queue can share capacity between sessions.
    """
    return {
        "input": "word " * int(input_tokens * 0.8),
        "prompt_cache_key": f"session-{session}",
    }


class SimulationTestCase(unittest.TestCase):
    """Plain ``asyncio.run``: the debug-mode loop of IsolatedAsyncioTestCase
    makes thousands of simulated wake-ups many times slower."""

    async def drive(self, clock: FakeClock, sessions) -> None:
        tasks = [asyncio.create_task(session) for session in sessions]
        for _ in range(int(DURATION / STEP)):
            await clock.advance(STEP)
        for task in tasks:
            task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            # A session that stopped early would make the load look lighter.
            if not isinstance(result, asyncio.CancelledError):
                raise AssertionError(f"A simulated task ended: {result!r}")


class AdmissionSimulationTests(SimulationTestCase):
    def test_a_failing_session_fails_the_simulation(self):
        async def broken() -> None:
            raise ValueError("unexpected")

        with self.assertRaisesRegex(AssertionError, "unexpected"):
            asyncio.run(self.drive(FakeClock(), [broken()]))

    def test_saturated_sessions_avoid_429s_and_keep_throughput(self):
        asyncio.run(self.saturated_sessions())

    def test_other_clients_on_the_deployment_are_respected(self):
        asyncio.run(self.shared_deployment())

    async def shared_deployment(self) -> None:
        """Another client uses 30% of the TPM; the proxy learns it from headers."""
        clock = FakeClock(start=1000.0, wall=1_800_000_037.0)
        handler = backoff.FoundryBackoff(
            clock,
            uniform=lambda: 0.5,
            jitter_ms=int,
            # Counted inline: a worker thread would race the simulated clock.
            offload_text_bytes=math.inf,
        )
        handler.controller.deployment(
            "astra",
            tpm=TPM,
            rpm=RPM,
            settings=AdmissionSettings(max_wait_seconds=DURATION),
        )
        azure = FakeAzure(clock)
        external = 500  # tokens per second: 30,000 per minute

        async def session(number: int) -> None:
            for turn in range(10_000):
                input_tokens, output_tokens = workload(number, turn)
                await handler.run(
                    "astra",
                    partial(azure.call, input_tokens, output_tokens),
                    data=body(number, input_tokens),
                )

        await self.drive(
            clock,
            [azure.other_client(external), *(session(n) for n in range(SESSIONS))],
        )

        counters = handler.controller.deployments["astra"].counters
        ours = azure.served_tokens / ((TPM - 60 * external) * DURATION / 60)
        # Measured: one 429 while the proxy first learns of the other client,
        # then none, at 96% of the capacity the other client leaves.
        self.assertLessEqual(azure.throttled, 3, counters)
        self.assertGreater(ours, 0.9, counters)
        self.measured_shared = (azure.throttled, ours)

    async def saturated_sessions(self) -> None:
        clock = FakeClock(start=1000.0, wall=1_800_000_037.0)
        handler = backoff.FoundryBackoff(
            clock,
            uniform=lambda: 0.5,
            jitter_ms=int,
            # Counted inline: a worker thread would race the simulated clock.
            offload_text_bytes=math.inf,
        )
        handler.controller.deployment(
            "astra",
            tpm=TPM,
            rpm=RPM,
            settings=AdmissionSettings(max_wait_seconds=DURATION),
        )
        azure = FakeAzure(clock)

        served = [0] * SESSIONS

        async def session(number: int) -> None:
            for turn in range(10_000):
                input_tokens, output_tokens = workload(number, turn)
                await handler.run(
                    "astra",
                    partial(azure.call, input_tokens, output_tokens),
                    data=body(number, input_tokens),
                )
                served[number] += input_tokens + output_tokens

        await self.drive(clock, [session(n) for n in range(SESSIONS)])

        counters = handler.controller.deployments["astra"].counters
        utilization = azure.served_tokens / (TPM * DURATION / 60)
        # Measured: no 429 at 93% of the TPM limit, close to the 96% the
        # previous wrapper reaches with some 230 rejected requests. The rest
        # is the price of the window guard, the input margin, and holding
        # capacity for a queue head while running requests settle.
        self.assertEqual(azure.throttled, 0, counters)
        self.assertGreater(utilization, 0.91, counters)
        # Sessions with larger requests do not crowd out the others: measured
        # within 18% of each other in tokens served.
        self.assertLess(max(served) / min(served), 1.25, served)

    def test_the_previous_wrapper_meets_429s(self):
        """A faithful model of the previous behaviour, for comparison.

        The previous wrapper (``main:foundry_local_proxy/foundry_backoff.py``) kept one
        cooldown per deployment, shared by all its requests. LiteLLM's local
        limiter compared a counter keyed by the UTC minute with the TPM before
        each attempt, and charged it only after a response succeeded. A local
        refusal waited for the next UTC minute; an Azure 429 waited for the
        longer retry hint, at least one second. Both added up to one second of
        random jitter, seeded here.
        """
        throttled, utilization = asyncio.run(self.previous_wrapper())

        # Measured: about 230 rejected requests at 96% of the TPM limit. Azure
        # counts each rejection against the deployment's rate limit.
        self.assertGreater(throttled, 150)
        self.assertGreater(utilization, 0.94)

    def test_the_previous_wrapper_on_a_shared_deployment(self):
        """The same model with another client using 30% of the TPM."""
        throttled, _ = asyncio.run(self.previous_wrapper(external=500))

        # Measured: about 235 rejected requests. Its share of what the other
        # client leaves is not compared: the fake checks only a request's
        # input on arrival, so outputs can push past the limit, and a wrapper
        # that overshoots can appear to use more than 100%.
        self.assertGreater(throttled, 150)

    async def previous_wrapper(self, external: int = 0) -> tuple[int, float]:
        """Run the model; returns (Azure 429s, share of the TPM served)."""
        clock = FakeClock(start=1000.0, wall=1_800_000_037.0)
        azure = FakeAzure(clock)
        jitter = random.Random(7)
        counted: dict[int, int] = {}
        not_before = 0.0

        def minute() -> int:
            return math.floor(clock.wall() / 60)

        def cool_down(seconds: float) -> None:
            nonlocal not_before
            delay = seconds + jitter.randint(0, 1000) / 1000
            not_before = max(not_before, clock.now() + delay)

        async def session(number: int) -> None:
            for turn in range(10_000):
                input_tokens, output_tokens = workload(number, turn)
                while True:
                    if not_before > clock.now():
                        await clock.sleep(not_before - clock.now())
                        continue
                    # LiteLLM's check: checked, not reserved, UTC-minute keyed.
                    if counted.get(minute(), 0) >= TPM:
                        cool_down(60 - clock.wall() % 60)
                        continue
                    try:
                        await azure.call(input_tokens, output_tokens)
                    except litellm.RateLimitError:
                        cool_down(2.0)  # The fake's retry-after-ms.
                        continue
                    # Charged after success, to the minute it finished in.
                    total = input_tokens + output_tokens
                    counted[minute()] = counted.get(minute(), 0) + total
                    break

        others = [azure.other_client(external)] if external else []
        await self.drive(clock, [*others, *(session(n) for n in range(SESSIONS))])

        utilization = azure.served_tokens / (TPM * DURATION / 60)
        return azure.throttled, utilization


if __name__ == "__main__":
    unittest.main()
