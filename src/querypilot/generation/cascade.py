"""Model cascade: try a cheap generator first, escalate only when QueryPilot's checks fail.

The validator, the database and the empty-result review judge every answer for
free, so the large model is called only for questions the cheap one got wrong.

``QueryPilot`` drives every generator through one generate -> validate ->
execute -> repair loop. For each question it asks the generator for an
``AttemptPlan`` (``start_attempts``): a plain generator gets a single tier with
``max_generation_attempts`` attempts, a ``CascadeSQLGenerator`` gets one tier
per model, each with its own attempt budget. When a tier's budget runs out on
a failure listed in ``escalate_on``, the loop asks the plan to escalate and the
next tier starts afresh with ``generate`` (it does not inherit the cheap tier's
SQL, so it cannot be anchored on a wrong query).
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from querypilot.core.types import DatabaseSchema, GeneratedSQL, ValidationResult
from querypilot.generation.sql_generator import SQLGenerator

# Escalation triggers, by the failure that ended a tier:
#   no_sql      the model returned no SQL (after the wider-schema retry)
#   validation  the SQL still fails validation after the tier's repair attempts
#   execution   the database rejected the SQL after the tier's repair attempts
#   empty       the query returned no rows, and still none after the empty-result review
ESCALATION_TRIGGERS: tuple[str, ...] = ("no_sql", "validation", "execution", "empty")

DEFAULT_TIER_ATTEMPTS = 2


@dataclass(frozen=True)
class CascadeTier:
    generator: SQLGenerator
    max_attempts: int = DEFAULT_TIER_ATTEMPTS
    # Label in answers, audit records and eval reports (default: the generator's model).
    name: str | None = None

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("A cascade tier needs max_attempts of at least 1.")

    @property
    def label(self) -> str:
        return self.name or tier_label(self.generator)


def tier_label(generator: Any) -> str:
    return getattr(generator, "model", None) or type(generator).__name__


class AttemptPlan:
    """Per-question attempt state: the current tier, its budget and the escalations so far.

    One plan serves one question, so a generator shared by several threads
    (eval workers, server requests) keeps no per-question state itself.
    """

    def __init__(
        self,
        tiers: Sequence[CascadeTier],
        escalate_on: frozenset[str],
        *,
        cascade: bool,
    ) -> None:
        if not tiers:
            raise ValueError("An attempt plan needs at least one tier.")
        self._tiers = list(tiers)
        self._escalate_on = escalate_on
        self._index = 0
        self._used = 0
        # True for a CascadeSQLGenerator, even before it escalates: answers and
        # audit records report a tier only for cascades.
        self.cascade = cascade
        self.escalations: list[tuple[str, str, str]] = []

    @property
    def tier(self) -> CascadeTier:
        return self._tiers[self._index]

    @property
    def label(self) -> str | None:
        return self.tier.label if self.cascade else None

    @property
    def has_attempts(self) -> bool:
        return self._used < self.tier.max_attempts

    @property
    def can_repair(self) -> bool:
        return self.has_attempts and callable(getattr(self.tier.generator, "repair", None))

    @property
    def escalated(self) -> bool:
        return bool(self.escalations)

    @property
    def escalation_reason(self) -> str | None:
        return self.escalations[-1][2] if self.escalations else None

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        self._used += 1
        return self.tier.generator.generate(question, schema, max_rows)

    def repair(
        self,
        question: str,
        schema: DatabaseSchema,
        max_rows: int,
        previous_sql: str,
        validation: ValidationResult,
    ) -> GeneratedSQL:
        self._used += 1
        return self.tier.generator.repair(  # type: ignore[attr-defined]
            question, schema, max_rows, previous_sql, validation
        )

    def escalate(self, reason: str) -> bool:
        """Move to the next tier when ``reason`` is an enabled trigger; False otherwise."""
        if reason not in self._escalate_on or self._index + 1 >= len(self._tiers):
            return False
        previous = self.tier.label
        self._index += 1
        self._used = 0
        self.escalations.append((previous, self.tier.label, reason))
        return True


class CascadeSQLGenerator:
    """Tiers of generators, cheapest first; see the module docstring.

    Called directly (``generate``/``repair``, e.g. by the ``generate_sql``
    tool, which never runs the SQL) it uses the first tier only: escalation
    needs the validator and the database, which only ``QueryPilot.ask`` and
    the eval runner apply.
    """

    def __init__(
        self,
        tiers: Sequence[CascadeTier | SQLGenerator],
        escalate_on: Iterable[str] = ESCALATION_TRIGGERS,
    ) -> None:
        resolved = [tier if isinstance(tier, CascadeTier) else CascadeTier(tier) for tier in tiers]
        if len(resolved) < 2:
            raise ValueError("A cascade needs at least two tiers.")
        labels = [tier.label for tier in resolved]
        if len(set(labels)) != len(labels):
            raise ValueError(
                f"Cascade tiers need distinct names; got {', '.join(labels)}. "
                "Set CascadeTier(name=...) to tell them apart."
            )
        triggers = frozenset(escalate_on)
        unknown = sorted(triggers - set(ESCALATION_TRIGGERS))
        if unknown:
            raise ValueError(
                f"Unknown escalation trigger(s) {', '.join(unknown)}; "
                f"use any of {', '.join(ESCALATION_TRIGGERS)}."
            )
        self.tiers: tuple[CascadeTier, ...] = tuple(resolved)
        self.escalate_on = triggers
        self.model = " > ".join(labels)

    def start_attempts(self) -> AttemptPlan:
        return AttemptPlan(self.tiers, self.escalate_on, cascade=True)

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        return self.tiers[0].generator.generate(question, schema, max_rows)

    def repair(
        self,
        question: str,
        schema: DatabaseSchema,
        max_rows: int,
        previous_sql: str,
        validation: ValidationResult,
    ) -> GeneratedSQL:
        first = self.tiers[0].generator
        repair = getattr(first, "repair", None)
        if not callable(repair):
            return first.generate(question, schema, max_rows)
        return repair(question, schema, max_rows, previous_sql, validation)


def start_attempts(generator: Any, max_attempts: int) -> AttemptPlan:
    """The attempt plan for one question: the generator's own, or one tier of ``max_attempts``."""
    start = getattr(generator, "start_attempts", None)
    if callable(start):
        return start()
    return AttemptPlan(
        [CascadeTier(generator, max_attempts=max(max_attempts, 1))], frozenset(), cascade=False
    )
