"""Run calls on worker threads on behalf of the calling thread.

Eval cost trackers attribute provider calls to the thread that runs a case.
Calls ``map_in_threads`` makes on worker threads report the calling thread
(``caller_thread``), so a case's parallel calls are still counted as its own.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")

_CALLER_THREAD: ContextVar[int | None] = ContextVar("querypilot_caller_thread", default=None)


def caller_thread() -> int:
    """The thread a call is made for: the ``map_in_threads`` caller, else the current thread."""
    return _CALLER_THREAD.get() or threading.get_ident()


def map_in_threads(fn: Callable[[T], R], items: Iterable[T], *, max_workers: int) -> list[R]:
    """``[fn(item) for item in items]`` on up to ``max_workers`` threads, in order."""
    owner = caller_thread()
    values = list(items)

    def run(item: T) -> R:
        token = _CALLER_THREAD.set(owner)
        try:
            return fn(item)
        finally:
            _CALLER_THREAD.reset(token)

    if max_workers <= 1 or len(values) <= 1:
        return [fn(item) for item in values]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(values))) as pool:
        return list(pool.map(run, values))
