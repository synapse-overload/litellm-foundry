"""Large bodies are counted in worker threads, within the queue's own limits.

The worker threads are real; a gate decides when they finish, and the fake clock
decides when a request's wait ends.
"""

import asyncio
import threading
from types import SimpleNamespace
from typing import override
import unittest
from unittest.mock import AsyncMock, patch

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from foundry_local_proxy import foundry_backoff as backoff
    from foundry_local_proxy.foundry_admission import AdmissionSettings

from tests.fakes import FakeClock, settle, until

LARGE = "x" * 200_000


def answer():
    usage = {"input_tokens": 10, "output_tokens": 1}
    return SimpleNamespace(id=None, usage=usage)


class CountingTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self):
        self.clock = FakeClock()
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)  # Never leave a worker thread waiting.
        self.counted = []

    def counter(self, text):
        self.counted.append(len(text))
        self.gate.wait(10)
        return len(text) // 4

    def start(self, *, workers=1, counter=None, **settings):
        self.handler = backoff.FoundryBackoff(
            self.clock,
            jitter_ms=lambda: 0,
            tokenizer=lambda: counter or self.counter,
            counting_workers=workers,
        )
        self.deployment = self.handler.controller.deployment(
            "astra", tpm=10**7, rpm=None, settings=AdmissionSettings(**settings)
        )
        self.azure = AsyncMock(side_effect=lambda: answer())

    def send(self, text=LARGE):
        body = {"input": text}
        return asyncio.create_task(self.handler.run("astra", self.azure, body))

    def codes(self, tasks):
        errors = [task.exception() for task in tasks if task.done()]
        refusals = [e for e in errors if isinstance(e, backoff.AdmissionError)]
        return [refusal.rejected.code for refusal in refusals]

    async def test_a_stuck_worker_leaves_no_hidden_backlog(self):
        self.start(max_queue=1, max_wait_seconds=1)
        tasks = [self.send() for _ in range(48)]
        await settle()

        # One is being counted, one may wait for the worker, the rest are told.
        self.assertEqual(self.codes(tasks), ["queue_full"] * 46)
        self.assertEqual(self.deployment.occupancy(), 1)
        self.assertEqual(len(self.handler.counting.waiting), 1)

        await self.clock.advance(1)
        self.assertEqual(sorted(self.codes(tasks))[46:], ["queue_timeout"] * 2)
        self.assertEqual(self.deployment.occupancy(), 0)
        self.assertEqual(len(self.handler.counting.waiting), 0)

        # The worker is still busy, so its slot is not free yet.
        self.assertEqual(self.handler.counting.free, 0)
        await self.clock.advance(2)
        self.gate.set()
        await until(lambda: self.handler.counting.free == 1)
        await settle()
        self.azure.assert_not_awaited()
        self.assertEqual(self.counted, [len(LARGE)])

        # Nothing leaked: the next request is served.
        await self.send_to_completion()

    async def send_to_completion(self):
        task = self.send()
        await until(task.done)
        await task

    async def test_waiting_for_a_worker_ends_in_order_of_arrival(self):
        self.start(max_queue=4)
        first, second, third = self.send(), self.send("y" * 150_000), self.send()
        await settle()
        self.assertEqual(self.deployment.snapshot()["queue"]["counting"], 3)

        self.gate.set()
        await until(lambda: first.done() and second.done() and third.done())
        self.assertEqual(self.counted, [len(LARGE), 150_000, len(LARGE)])
        self.assertEqual(self.azure.await_count, 3)

    async def test_a_cancelled_request_frees_its_place_but_not_the_worker(self):
        self.start(max_queue=1)
        counting, waiting = self.send(), self.send()
        await settle()

        waiting.cancel()
        counting.cancel()
        await settle()
        self.assertTrue(waiting.cancelled() and counting.cancelled())
        self.assertEqual(len(self.handler.counting.waiting), 0)  # The body is gone.
        self.assertEqual(self.deployment.preparations, [])
        self.assertEqual(self.handler.counting.free, 0)

        following = self.send()
        refused = self.send()
        await settle()
        self.assertEqual(self.codes([following, refused]), ["queue_full"])

        self.gate.set()
        await until(following.done)
        self.azure.assert_awaited_once()
        self.assertEqual(self.handler.counting.free, 1)

    async def test_a_count_that_ends_too_late_is_never_sent(self):
        """The loop stalls, so no timer ends the wait before the worker does."""
        self.start(max_wait_seconds=5)
        task = self.send()
        await settle()
        self.clock.time += 6
        self.gate.set()

        await until(task.done)
        self.assertEqual(self.codes([task]), ["queue_timeout"])
        self.azure.assert_not_awaited()

    async def test_a_zero_wait_estimates_a_large_body_instead_of_waiting(self):
        self.start(max_wait_seconds=0)
        for _ in range(3):
            await self.handler.run("astra", self.azure, {"input": LARGE})

        self.assertEqual(self.azure.await_count, 3)
        self.assertEqual(self.counted, [])  # No worker, and no tokenizer.
        # Reserved by its bytes, and no basis for learning.
        estimator = self.handler.controller.estimator
        self.assertEqual(estimator.calibration("astra").samples, 0)

    async def test_small_bodies_are_not_held_up_by_busy_workers(self):
        self.start(max_queue=1)
        large = self.send()
        await settle()
        self.gate.set()  # Counting on the loop must not block on the gate.
        small = self.send("hello")
        await until(lambda: small.done() and large.done())
        self.assertEqual(self.azure.await_count, 2)

    async def test_a_failing_tokenizer_costs_accuracy_not_the_request(self):
        def broken(text):
            raise RuntimeError("tokenizer")

        self.start(counter=broken)
        for text in (LARGE, "a small body, counted on the event loop"):
            with (
                self.subTest(size=len(text)),
                self.assertLogs("foundry.admission", "ERROR") as logs,
            ):
                task = self.send(text)
                await until(task.done)
                await task
            self.assertIn("RuntimeError", logs.output[0])
        self.assertEqual(self.azure.await_count, 2)
        self.assertEqual(self.handler.counting.free, 1)

    async def test_text_that_makes_the_real_tokenizer_panic_is_still_sent(self):
        """A panic is no ``Exception``, so it used to end the request unsent."""
        count = backoff.load_o200k()
        assert count is not None
        text = " " * 1_000_000
        with self.assertRaises(backoff.TokenizerCrashed):
            count(text)

        self.start(counter=count)
        with self.assertLogs("foundry.admission", "ERROR") as logs:
            task = self.send(text)
            await until(task.done)
            await task
        self.assertIn("TokenizerCrashed", logs.output[0])
        self.azure.assert_awaited_once()
        self.assertEqual(self.handler.counting.free, 1)

    async def test_a_body_nested_too_deeply_to_walk_is_still_sent(self):
        nested: object = "deep"
        for _ in range(100_000):
            nested = [nested]

        self.start()
        self.gate.set()
        with self.assertLogs("foundry.admission", "ERROR") as logs:
            await self.handler.run("astra", self.azure, {"input": nested})
        self.assertIn("RecursionError", logs.output[0])
        self.azure.assert_awaited_once()
