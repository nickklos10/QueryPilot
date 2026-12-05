from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from querypilot import QueryPilot
from querypilot.core.types import MetricDefinition
from querypilot.evals.cost import (
    AnthropicCostTracker,
    CascadeCostTracker,
    CostTracker,
    LocalCostTracker,
    NullCostTracker,
    OpenAICostTracker,
)
from querypilot.evals.loader import load_suite, load_suite_dir
from querypilot.evals.pipeline import QueryPilotFactory
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite
from querypilot.generation.sql_generator import DemoSQLGenerator, SQLGenerator
from querypilot.verified.store import VerifiedStore

GENERATOR_NAMES = ("demo", "openai", "anthropic", "openai-compatible")

DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-6"
DEFAULT_LOCAL_MODEL = "llama3.1"


def build_generator(
    name: str,
    *,
    model: str | None = None,
    base_url: str | None = None,
    effort: str | None = None,
    thinking: str | None = None,
) -> SQLGenerator:
    """Build a named generator. ``effort``/``thinking`` apply to ``anthropic`` only."""
    normalized = name.lower()
    if (effort or thinking) and normalized != "anthropic":
        raise ValueError(
            f"effort and thinking apply to the anthropic generator only, not {name!r}."
        )
    if normalized == "demo":
        return DemoSQLGenerator()
    if normalized == "openai":
        from querypilot.generation.llm import OpenAISQLGenerator

        return OpenAISQLGenerator(model=model or DEFAULT_OPENAI_MODEL)
    if normalized == "anthropic":
        from querypilot.generation.llm import AnthropicSQLGenerator

        return AnthropicSQLGenerator(
            model=model or DEFAULT_ANTHROPIC_MODEL, effort=effort, thinking=thinking
        )
    if normalized == "openai-compatible":
        from querypilot.generation.llm import OpenAICompatibleSQLGenerator

        return OpenAICompatibleSQLGenerator(
            model=model or DEFAULT_LOCAL_MODEL,
            base_url=base_url,
        )
    raise ValueError(
        f"Unknown generator {name!r}. Supported: {', '.join(GENERATOR_NAMES)}."
    )


_THINKING_LABELS = {"off": "nothink", "adaptive": "think"}


def generator_label(
    provider: str, model: str | None = None, effort: str | None = None, thinking: str | None = None
) -> str:
    """``provider[:model][@effort+thinking]``, the form ``--generators`` takes."""
    label = f"{provider}:{model}" if model else provider
    options = [o for o in (effort, _THINKING_LABELS.get(thinking or "")) if o]
    return f"{label}@{'+'.join(options)}" if options else label


def build_cascade(
    tiers: Sequence[Mapping[str, Any]],
    *,
    escalate_on: Iterable[str] | None = None,
    base_url: str | None = None,
    voting: Mapping[str, Any] | None = None,
) -> Any:
    """Build a ``CascadeSQLGenerator`` from tier settings, cheapest first.

    Each tier takes ``provider`` plus the ``build_generator`` options
    (``model``, ``base_url``, ``effort``, ``thinking``) and ``max_attempts``
    (default 2). ``base_url`` is the default for tiers that set none.
    ``voting`` (``samples``, ``temperature``) turns on the first tier's vote.
    """
    from querypilot.generation.cascade import (
        DEFAULT_TIER_ATTEMPTS,
        ESCALATION_TRIGGERS,
        CascadeSQLGenerator,
        CascadeTier,
    )
    from querypilot.generation.voting import VotingSettings

    built = []
    for tier in tiers:
        options = {key: value for key, value in tier.items() if value is not None}
        provider = str(options.pop("provider", "") or "").lower()
        if not provider or provider == "auto":
            raise ValueError("Each cascade tier needs an explicit provider (not auto).")
        attempts = int(options.pop("max_attempts", DEFAULT_TIER_ATTEMPTS))
        name = options.pop("name", None)
        options.setdefault("base_url", base_url)
        generator = build_generator(provider, **options)
        label = name or generator_label(
            provider,
            getattr(generator, "model", None),
            options.get("effort"),
            options.get("thinking"),
        )
        built.append(CascadeTier(generator, max_attempts=attempts, name=label))
    return CascadeSQLGenerator(
        built,
        escalate_on=ESCALATION_TRIGGERS if escalate_on is None else escalate_on,
        voting=VotingSettings(**voting) if voting is not None else None,
    )


def build_cost_tracker_factory(name: str) -> Callable[[], CostTracker]:
    normalized = name.lower()
    if normalized == "demo":
        return NullCostTracker
    if normalized == "openai":
        return OpenAICostTracker
    if normalized == "anthropic":
        return AnthropicCostTracker
    if normalized == "openai-compatible":
        return LocalCostTracker
    raise ValueError(
        f"Unknown generator {name!r}. Supported: {', '.join(GENERATOR_NAMES)}."
    )


def cost_tracker_factory_for(generator: SQLGenerator) -> Callable[[], CostTracker]:
    """The cost tracker matching a generator object, including a cascade's tiers."""
    tiers = getattr(generator, "tiers", None)
    if tiers is not None:
        factories = [(tier.label, cost_tracker_factory_for(tier.generator)) for tier in tiers]
        return lambda: CascadeCostTracker([(label, make()) for label, make in factories])
    from querypilot.generation.llm import (
        AnthropicSQLGenerator,
        OpenAICompatibleSQLGenerator,
        OpenAISQLGenerator,
    )

    if isinstance(generator, OpenAICompatibleSQLGenerator):
        return LocalCostTracker
    if isinstance(generator, OpenAISQLGenerator):
        return OpenAICostTracker
    if isinstance(generator, AnthropicSQLGenerator):
        return AnthropicCostTracker
    return NullCostTracker


def build_qp_factory(
    *,
    database_url: str,
    dialect: str = "sqlite",
    generator: SQLGenerator,
    max_rows: int = 100,
    timeout_seconds: int = 10,
    max_generation_attempts: int = 3,
    verified: VerifiedStore | None = None,
    verified_examples: int = 0,
    metrics: Mapping[str, MetricDefinition] | None = None,
) -> QueryPilotFactory:
    def _make(case: BenchmarkCase) -> QueryPilot:
        url = case.fixture_db or database_url
        case_dialect = case.fixture_dialect or dialect
        return QueryPilot.connect(
            database_url=url,
            dialect=case_dialect,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
            max_generation_attempts=max_generation_attempts,
            generator=generator,
            verified=verified,
            verified_examples=verified_examples,
            metrics=metrics,
        )

    return _make


def load_suite_or_dir(path: str | Path) -> BenchmarkSuite:
    target = Path(path)
    if target.is_dir():
        return load_suite_dir(target)
    return load_suite(target)
