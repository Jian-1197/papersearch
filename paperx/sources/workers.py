"""Bounded daemon workers for blocking connectors, using public Python APIs.

A timed-out socket may outlive its asyncio caller. Isolate providers so that a
stalled one cannot occupy every worker. Never submit these calls to the loop's
default executor, which asyncio.run joins during shutdown.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from concurrent.futures import Future
from typing import Any, Callable

from ..core.config import REGISTERED_SOURCES
from ..core.model import Paper
from .base import Source, request_budget

Job = Callable[[], None]


class _Workers:
    """Bound running calls across event loops. Idle threads exit immediately."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self.running = 0
        self.pending: deque[Job] = deque()
        self.lock = threading.Lock()

    def submit(self, job: Job) -> None:
        with self.lock:
            if self.running >= self.capacity:
                self.pending.append(job)
                return
            thread = threading.Thread(target=self._run, args=(job,), name="paperx-src", daemon=True)
            thread.start()
            self.running += 1

    def discard(self, job: Job) -> None:
        with self.lock:
            if job in self.pending:
                self.pending.remove(job)

    def _run(self, job: Job) -> None:
        while True:
            job()
            with self.lock:
                if not self.pending:
                    self.running -= 1
                    return
                job = self.pending.popleft()


# One spare per provider allows a subsequent request while a timed-out one
# unwinds. Requests to a given host still share the normal rate limiter.
_PROVIDERS = {name: _Workers(2) for name in REGISTERED_SOURCES}
_CUSTOM = _Workers(8)


async def search_one(
    source: Source, query: str, limit: int, kwargs: dict[str, Any], timeout: float | None
) -> tuple[list[Paper], bool]:
    workers = _PROVIDERS.get(getattr(source, "name", ""), _CUSTOM)
    stop = threading.Event()
    deadline = time.monotonic() + timeout if timeout is not None else None
    result: Future[list[Paper]] = Future()

    def run() -> None:
        if not result.set_running_or_notify_cancel():
            return
        try:
            remaining = None if deadline is None else deadline - time.monotonic()
            if stop.is_set() or (remaining is not None and remaining <= 0):
                raise TimeoutError("source timed out waiting for a worker")
            with request_budget(remaining, stop):
                papers = source.search(query, limit=limit, **kwargs)
        except StopIteration:
            # asyncio futures cannot transport StopIteration across the await boundary.
            result.set_exception(RuntimeError("connector unexpectedly raised StopIteration"))
        except BaseException as exc:
            result.set_exception(exc)
        else:
            result.set_result(papers)

    workers.submit(run)
    try:
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        return await asyncio.wait_for(asyncio.wrap_future(result), remaining), False
    except TimeoutError:
        if timeout is None:
            raise
        return [], True
    finally:
        stop.set()
        if result.cancel():
            workers.discard(run)
