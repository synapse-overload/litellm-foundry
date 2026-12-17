"""A controllable clock for the admission tests."""

import asyncio
from collections.abc import Callable
import heapq
import itertools


class FakeClock:
    """Time moves only when a test calls ``advance``.

    With ``auto=True``, every ``sleep`` advances time by its own duration at
    once, which suits tests of a single request's retry sequence.
    """

    def __init__(
        self,
        start: float = 1000.0,
        *,
        wall: float = 1_800_000_000.0,
        auto: bool = False,
    ) -> None:
        self.time = start
        self.wall_offset = wall - start
        self.auto = auto
        self.sleeps: list[float] = []
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    def now(self) -> float:
        return self.time

    def wall(self) -> float:
        return self.time + self.wall_offset

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self.auto:
            self.time += seconds
            await asyncio.sleep(0)
            return

        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self.time + seconds, next(self._order), future))
        await future

    @property
    def pending_sleepers(self) -> int:
        return sum(not future.done() for _, _, future in self._sleepers)

    async def advance(self, seconds: float) -> None:
        """Move time forward, waking each sleeper at its own deadline."""
        target = self.time + seconds
        await settle()

        while self._sleepers and self._sleepers[0][0] <= target:
            deadline, _, future = heapq.heappop(self._sleepers)
            self.time = max(self.time, deadline)
            if not future.done():
                future.set_result(None)
                await settle()

        self.time = target
        await settle()


async def settle(rounds: int = 25) -> None:
    """Let every runnable task run until it blocks again."""
    for _ in range(rounds):
        await asyncio.sleep(0)


async def until(condition: Callable[[], object], seconds: float = 10.0) -> None:
    """Wait in real time for something a real thread or socket has to do."""
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.002)
