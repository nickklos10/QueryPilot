"""Shared limits for caller data, model context, and materialized results."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Condition, Lock
from time import monotonic

MAX_SQL_BYTES = 64 * 1024
MAX_QUESTION_BYTES = 8 * 1024
MAX_PROMPT_BYTES = 256 * 1024
MAX_RESULT_BYTES = 2 * 1024 * 1024
_MAX_CONCURRENT_GENERATIONS = 4
_MAX_GENERATIONS_PER_MINUTE = 120


class InputSizeLimitError(ValueError):
    pass


class ResultSizeLimitError(ValueError):
    pass


class GenerationBusyError(RuntimeError):
    pass


def require_size(text: str, limit: int, label: str) -> None:
    if len(text) > limit or len(text.encode("utf-8", errors="replace")) > limit:
        raise InputSizeLimitError(f"{label} exceeds the {limit}-byte limit.")


class GenerationBudget:
    """Per-client provider-call limits shared by audit-scoped copies.

    ``reserve`` fails at once when every slot is busy, unless ``wait`` gives it
    that many seconds to free up (voting samples queue for slots this way). The
    per-minute limit never waits.
    """

    def __init__(self) -> None:
        self._lock = Condition(Lock())
        self._started: deque[float] = deque()
        self._in_flight = 0

    @property
    def max_concurrent(self) -> int:
        return _MAX_CONCURRENT_GENERATIONS

    @contextmanager
    def reserve(self, *, wait: float = 0.0) -> Iterator[None]:
        with self._lock:
            deadline = monotonic() + wait
            while self._in_flight >= _MAX_CONCURRENT_GENERATIONS:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise GenerationBusyError("SQL generation is busy. Try again shortly.")
                self._lock.wait(remaining)
            now = monotonic()
            while self._started and self._started[0] <= now - 60:
                self._started.popleft()
            if len(self._started) >= _MAX_GENERATIONS_PER_MINUTE:
                raise GenerationBusyError("SQL generation has reached its per-minute limit.")
            self._started.append(now)
            self._in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self._in_flight -= 1
                self._lock.notify()
