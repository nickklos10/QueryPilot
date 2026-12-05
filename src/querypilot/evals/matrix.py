"""Run several generators against one suite and rank them on one leaderboard."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from querypilot.evals.factory import (
    GENERATOR_NAMES,
    build_cascade,
    build_cost_tracker_factory,
    build_generator,
    build_qp_factory,
    cost_tracker_factory_for,
    generator_label,
)
from querypilot.evals.leaderboard import Leaderboard, build_leaderboard
from querypilot.evals.suite import BenchmarkSuite
from querypilot.evals.suite_runner import SuiteReport, run_suite


class MatrixError(ValueError):
    """Raised for an unusable --generators value."""


_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_THINKING_OPTIONS = {"nothink": "off", "think": "adaptive"}


@dataclass(frozen=True)
class GeneratorSpec:
    provider: str
    model: str | None = None
    effort: str | None = None
    thinking: str | None = None

    @property
    def label(self) -> str:
        return generator_label(self.provider, self.model, self.effort, self.thinking)

    @property
    def slug(self) -> str:
        return _slug(self.label)


@dataclass(frozen=True)
class CascadeSpec:
    """Tiers joined by ``>``, cheapest first, e.g. ``anthropic:claude-haiku-5-5>anthropic:claude-sonnet-5-5``."""

    tiers: tuple[GeneratorSpec, ...]
    provider: str = "cascade"

    @property
    def model(self) -> str:
        return " > ".join(tier.label for tier in self.tiers)

    @property
    def label(self) -> str:
        return ">".join(tier.label for tier in self.tiers)

    @property
    def slug(self) -> str:
        return "cascade__" + "_to_".join(tier.slug for tier in self.tiers)


def _slug(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", label.replace(":", "__"))


AnySpec = GeneratorSpec | CascadeSpec


@dataclass
class MatrixResult:
    reports: list[SuiteReport]
    leaderboard: Leaderboard


def parse_generator_specs(value: str) -> list[AnySpec]:
    """Parse ``provider[:model][@options],...``.

    Only the first colon splits, so local model tags such as
    ``openai-compatible:llama3.1:8b`` keep their own colon. Anthropic entries
    take ``@`` options joined by ``+``: an effort level (``low`` .. ``max``),
    ``nothink`` (thinking off) or ``think`` (adaptive thinking), e.g.
    ``anthropic:claude-haiku-5-5@low+nothink``. Entries joined by ``>`` form a
    cascade, cheapest first (``anthropic:claude-haiku-5-5>anthropic:claude-sonnet-5-5``).
    """
    specs: list[AnySpec] = []
    for raw in value.split(","):
        item = raw.strip()
        if not item:
            continue
        if ">" in item:
            parts = [part.strip() for part in item.split(">")]
            if not all(parts):
                raise MatrixError(f"A cascade needs two or more tiers joined by '>': {item!r}.")
            specs.append(CascadeSpec(tuple(_parse_one(part) for part in parts)))
            continue
        specs.append(_parse_one(item))
    if not specs:
        raise MatrixError("--generators needs at least one provider[:model].")
    labels = [spec.label for spec in specs]
    duplicates = sorted({label for label in labels if labels.count(label) > 1})
    if duplicates:
        raise MatrixError(f"Duplicate generators: {', '.join(duplicates)}.")
    return specs


def _parse_one(item: str) -> GeneratorSpec:
    head, _, options = item.partition("@")
    provider, _, model = head.partition(":")
    provider = provider.strip().lower()
    if provider not in GENERATOR_NAMES:
        raise MatrixError(
            f"Unknown generator {provider!r} in {item!r}. "
            f"Supported: {', '.join(GENERATOR_NAMES)}."
        )
    effort, thinking = _parse_options(item, options)
    if (effort or thinking) and provider != "anthropic":
        raise MatrixError(f"@options apply to anthropic generators only: {item!r}.")
    return GeneratorSpec(
        provider=provider, model=model.strip() or None, effort=effort, thinking=thinking
    )


def _parse_options(item: str, options: str) -> tuple[str | None, str | None]:
    effort: str | None = None
    thinking: str | None = None
    for raw in filter(None, (o.strip().lower() for o in options.split("+"))):
        if raw in _EFFORTS and effort is None:
            effort = raw
        elif raw in _THINKING_OPTIONS and thinking is None:
            thinking = _THINKING_OPTIONS[raw]
        else:
            raise MatrixError(
                f"Bad option {raw!r} in {item!r}; use one effort level "
                f"({', '.join(_EFFORTS)}) and/or one of nothink, think."
            )
    return effort, thinking


def run_matrix(
    suite: BenchmarkSuite,
    specs: list[AnySpec],
    *,
    database_url: str,
    dialect: str = "sqlite",
    base_url: str | None = None,
    max_workers: int = 1,
    max_rows: int = 100,
    timeout_seconds: int = 10,
    min_correctness: float | None = None,
    on_report: Callable[[AnySpec, SuiteReport], None] | None = None,
) -> MatrixResult:
    """Run every generator in ``specs`` over ``suite``, one after another.

    All generators are built before any case runs, so a missing API key or SDK
    fails the whole matrix up front instead of after earlier generators have
    spent money.
    """
    generators = [build_spec_generator(spec, base_url) for spec in specs]

    reports: list[SuiteReport] = []
    for spec, generator in zip(specs, generators):
        report = run_suite(
            suite,
            qp_factory=build_qp_factory(
                database_url=database_url,
                dialect=dialect,
                generator=generator,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
            ),
            cost_tracker_factory=(
                cost_tracker_factory_for(generator)
                if isinstance(spec, CascadeSpec)
                else build_cost_tracker_factory(spec.provider)
            ),
            max_workers=max_workers,
            generator_name=spec.provider,
            model_name=getattr(generator, "model", None) or spec.model,
            database_url=database_url or None,
        )
        reports.append(report)
        if on_report is not None:
            on_report(spec, report)

    board = build_leaderboard(
        reports,
        labels=[spec.label for spec in specs],
        min_correctness=min_correctness,
    )
    return MatrixResult(reports=reports, leaderboard=board)


def build_spec_generator(
    spec: AnySpec, base_url: str | None = None, *, voting: dict[str, Any] | None = None
) -> Any:
    """Build the generator a parsed ``--generators`` entry names (``voting``: cascades only)."""
    if isinstance(spec, CascadeSpec):
        return build_cascade(
            [
                {
                    "provider": tier.provider,
                    "model": tier.model,
                    "effort": tier.effort,
                    "thinking": tier.thinking,
                    "name": tier.label,
                }
                for tier in spec.tiers
            ],
            base_url=base_url,
            voting=voting,
        )
    return build_generator(
        spec.provider,
        model=spec.model,
        base_url=base_url,
        effort=spec.effort,
        thinking=spec.thinking,
    )


def write_matrix(result: MatrixResult, specs: list[AnySpec], output_dir: str | Path) -> Path:
    """Write one SuiteReport JSON per generator plus ``leaderboard.{md,json}``."""
    from querypilot.evals.leaderboard import write_json as write_board_json
    from querypilot.evals.leaderboard import write_markdown
    from querypilot.evals.report import write_json as write_report_json

    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    for spec, report in zip(specs, result.reports):
        write_report_json(report, target / f"{spec.slug}.json")
    write_markdown(result.leaderboard, target / "leaderboard.md")
    write_board_json(result.leaderboard, target / "leaderboard.json")
    return target
