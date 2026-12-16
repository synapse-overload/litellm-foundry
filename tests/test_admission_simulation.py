"""A deterministic load simulation: does admission avoid 429s without waste?

A fake Azure deployment enforces a sliding 60-second token window. It counts a
request's input when the request arrives and its output when the response
completes, and it reports accurate ``x-ratelimit-*`` headers. Six agent
sessions keep it saturated for ten simulated minutes, once through the
admission controller and once through a model of the previous behaviour: a
counter keyed by UTC minute that is checked, not reserved, and charged only
after a response succeeds.
"""

import asyncio
from functools import partial
import math
import unittest
from unittest.mock import patch

import httpx

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    import litellm

    from scripts import foundry_backoff as backoff
    from scripts.foundry_admission import AdmissionSettings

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


def body(input_tokens: int) -> dict[str, object]:
    # About four bytes of English per token; the estimator does not know that.
    return {"input": "word " * int(input_tokens * 0.8)}


class SimulationTestCase(unittest.TestCase):
    """Plain ``asyncio.run``: the debug-mode loop of IsolatedAsyncioTestCase
    makes thousands of simulated wake-ups many times slower."""

    async def drive(self, clock: FakeClock, sessions) -> None:
        tasks = [asyncio.create_task(session) for session in sessions]
        for _ in range(int(DURATION / STEP)):
            await clock.advance(STEP)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class AdmissionSimulationTests(SimulationTestCase):
    def test_saturated_sessions_avoid_429s_and_keep_throughput(self):
        asyncio.run(self.saturated_sessions())

    async def saturated_sessions(self) -> None:
        clock = FakeClock(start=1000.0, wall=1_800_000_037.0)
        handler = backoff.FoundryBackoff(clock, uniform=lambda: 0.5, jitter_ms=int)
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
                    data=body(input_tokens),
                )
                served[number] += input_tokens + output_tokens

        await self.drive(clock, [session(n) for n in range(SESSIONS)])

        counters = handler.controller.deployments["astra"].counters
        utilization = azure.served_tokens / (TPM * DURATION / 60)
        # Measured: no 429 and 92% of the TPM limit. The rest is the price of
        # the safety margins: the window guard, the input margin, and the
        # output reservation held while a request runs.
        self.assertEqual(azure.throttled, 0, counters)
        self.assertGreater(utilization, 0.88, counters)
        # Sessions with larger requests do not crowd out the others.
        self.assertLess(max(served) / min(served), 1.2, served)

    def test_the_previous_check_only_minute_counter_meets_429s(self):
        """A model of the old behaviour on the same workload, for comparison."""
        asyncio.run(self.check_only_minute_counter())

    async def check_only_minute_counter(self) -> None:
        clock = FakeClock(start=1000.0, wall=1_800_000_037.0)
        azure = FakeAzure(clock)
        counted: dict[int, int] = {}

        def minute() -> int:
            return math.floor(clock.wall() / 60)

        async def session(number: int) -> None:
            for turn in range(10_000):
                input_tokens, output_tokens = workload(number, turn)
                while True:
                    # Checked, not reserved, and keyed by the UTC minute.
                    if counted.get(minute(), 0) >= TPM:
                        await clock.sleep(60 - clock.wall() % 60)
                        continue
                    try:
                        await azure.call(input_tokens, output_tokens)
                    except litellm.RateLimitError:
                        await clock.sleep(2.0)
                        continue
                    # Charged after success, to the minute it finished in.
                    total = input_tokens + output_tokens
                    counted[minute()] = counted.get(minute(), 0) + total
                    break

        await self.drive(clock, [session(n) for n in range(SESSIONS)])

        # Measured: about 1,500 rejected requests, each of which Azure still
        # counts against the deployment's rate limit.
        self.assertGreater(azure.throttled, 1_000)


if __name__ == "__main__":
    unittest.main()
