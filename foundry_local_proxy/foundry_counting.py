"""Measure large request bodies in worker threads, without a hidden backlog.

Tokenizing megabytes of text would hold up every stream on the event loop, so
it happens in a few worker threads. An executor's own queue has no limit and
keeps every body alive until a worker reaches it, so nothing is submitted
unless a worker is free. Requests beyond that wait here, each holding a slot of
its deployment's queue and subject to its own deadline.

All state belongs to the event loop; a worker only runs the function it is
given and hands back the result.
"""

import asyncio
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from .foundry_admission import Deployment, Preparation
    from .foundry_estimate import BodyMeasure
else:
    from foundry_admission import Deployment, Preparation
    from foundry_estimate import BodyMeasure

# Counting a typical agent turn takes tens of milliseconds, so a few workers
# keep up with many sessions; more would mostly compete for the interpreter.
COUNTING_WORKERS = 4

type Work = Callable[[], BodyMeasure]


class CountingPool:
    """A fixed number of workers and the requests waiting for one."""

    def __init__(self, workers: int = COUNTING_WORKERS) -> None:
        self._executor = ThreadPoolExecutor(workers, "foundry-count")
        # Falls when a job is submitted and rises only when it has really
        # ended, even if the request that wanted it left long before.
        self.free = workers
        self.waiting: deque[tuple[Preparation, Work]] = deque()

    async def measure(
        self, deployment: Deployment, deadline: float, work: Work
    ) -> BodyMeasure:
        """Run ``work`` in a worker; raise ``AdmissionRejected`` if none is in time."""
        if not self.free and deployment.occupancy() >= deployment.settings.max_queue:
            raise deployment.queue_full(None, 0)

        entry = deployment.prepare(deadline)
        try:
            if self.free:
                self._start(entry, work)
            else:
                self.waiting.append((entry, work))
            result: BodyMeasure = await entry.future
            return result
        finally:
            deployment.finish_preparation(entry)
            # Let go of the body if the request left before a worker took it.
            self.waiting = deque(item for item in self.waiting if item[0] is not entry)

    def _start(self, entry: Preparation, work: Work) -> None:
        loop = asyncio.get_running_loop()
        job = self._executor.submit(work)
        self.free -= 1
        entry.waiting = False
        job.add_done_callback(partial(_hand_over, loop, partial(self._ended, entry)))

    def _ended(self, entry: Preparation, job: Future[BodyMeasure]) -> None:
        """A worker is free again: deliver its result and give it the next body."""
        self.free += 1
        if not entry.future.done():
            if (error := job.exception()) is not None:
                entry.future.set_exception(error)
            else:
                entry.future.set_result(job.result())

        while self.free and self.waiting:
            following, work = self.waiting.popleft()
            if not following.future.done():
                self._start(following, work)


def _hand_over(
    loop: asyncio.AbstractEventLoop,
    ended: Callable[[Future[BodyMeasure]], None],
    job: Future[BodyMeasure],
) -> None:
    """Move a finished job from its worker thread to the event loop."""
    with suppress(RuntimeError):  # The loop has closed; nobody is waiting.
        loop.call_soon_threadsafe(ended, job)
