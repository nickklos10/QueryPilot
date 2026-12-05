"""Multi-sample voting: a few cheap samples that agree beat one expensive guess.

When the cascade's first tier fails a question (its attempts ran out on an
escalation trigger), ``QueryPilot`` draws ``samples`` fresh candidates from that
tier before calling the next one. Each candidate is validated and run like any
answer; a candidate that fails validation, errors in the database, returns no
rows or fails a result-shape check (``execution.shape``) does not vote. The
others are grouped by result fingerprint (sorted rows, values compared without
column names, floats rounded), and the largest group answers when it holds a
strict majority of the samples drawn. Otherwise, ties included, the question
escalates as before.

Samples come from the tier's ``sample`` method when it has one (OpenAI and
OpenAI-compatible generators, at ``temperature`` where the model accepts it),
else from ``generate``. They run in parallel inside the client's generation
budget (``core.limits``): at most 4 calls at once and 120 a minute.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from querypilot.core.types import GeneratedSQL, QueryResult, ValidationResult

DEFAULT_SAMPLES = 3
DEFAULT_TEMPERATURE = 0.7
# Decimal places floats are rounded to before results are compared.
ROUND_DIGITS = 4


@dataclass(frozen=True)
class VotingSettings:
    samples: int = DEFAULT_SAMPLES
    # Sampling temperature for generators that accept one; None keeps each
    # model's default sampling.
    temperature: float | None = DEFAULT_TEMPERATURE

    def __post_init__(self) -> None:
        if self.samples < 2:
            raise ValueError("Voting needs at least 2 samples.")
        if self.temperature is not None and not 0 <= self.temperature <= 2:
            raise ValueError("Voting temperature must be between 0 and 2.")


@dataclass
class Candidate:
    """One sample and what QueryPilot's checks made of it."""

    generated: GeneratedSQL
    validation: ValidationResult | None = None
    result: QueryResult | None = None
    # Why the candidate cannot vote (no_sql, validation, execution, empty, shape);
    # None for a candidate whose result counts.
    rejected: str | None = None

    @property
    def fingerprint(self) -> tuple[Any, ...] | None:
        if self.rejected is not None or self.result is None:
            return None
        return result_fingerprint(self.result.rows)


def result_fingerprint(rows: Iterable[dict[str, Any]]) -> tuple[Any, ...]:
    """Rows as a comparable value: column names and row order ignored, floats rounded."""
    normalized = [tuple(_normalize(value) for value in row.values()) for row in rows]
    return tuple(sorted(normalized, key=repr))


def _normalize(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return repr(value)
        value = round(value, ROUND_DIGITS)
        return int(value) if value.is_integer() else value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


def select_majority(candidates: Sequence[Candidate], samples: int) -> tuple[Candidate | None, int]:
    """The winning candidate (or None) and the size of the largest agreeing group.

    A group wins only with more than half of ``samples``; a tie for largest
    group never wins. Within the winning group the shortest SQL is returned
    (ties broken alphabetically), so the choice does not depend on the order
    the samples arrived in.
    """
    groups: dict[tuple[Any, ...], list[Candidate]] = {}
    for candidate in candidates:
        fingerprint = candidate.fingerprint
        if fingerprint is not None:
            groups.setdefault(fingerprint, []).append(candidate)
    if not groups:
        return None, 0
    largest = max(len(group) for group in groups.values())
    leaders = [group for group in groups.values() if len(group) == largest]
    if len(leaders) > 1 or largest * 2 <= samples:
        return None, largest
    winner = min(leaders[0], key=lambda c: (len(c.generated.sql or ""), c.generated.sql or ""))
    return winner, largest


def draw_samples(
    sample: Callable[[], GeneratedSQL],
    count: int,
    *,
    question: str,
    max_workers: int,
) -> list[GeneratedSQL]:
    """``count`` calls of ``sample`` on up to ``max_workers`` threads.

    A sample that raises (a busy budget, a provider error) comes back as a
    ``GeneratedSQL`` with no SQL and the error, so it simply does not vote.
    """
    from querypilot.core.threads import map_in_threads

    def one(_: int) -> GeneratedSQL:
        try:
            return sample()
        except Exception as exc:  # noqa: BLE001 - a failed sample does not vote
            return GeneratedSQL(question=question, sql=None, errors=[f"Sample failed: {exc}"])

    return map_in_threads(one, range(count), max_workers=max_workers)
