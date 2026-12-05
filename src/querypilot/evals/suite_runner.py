from __future__ import annotations

import statistics
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from pydantic import BaseModel, Field

from querypilot.evals.cost import CostTracker, NullCostTracker
from querypilot.evals.pipeline import (
    CaseResult,
    FailureCategory,
    QueryPilotFactory,
    run_case,
)
from querypilot.evals.suite import (
    BenchmarkCase,
    BenchmarkSuite,
    SuiteThresholds,
)


class TagRollup(BaseModel):
    tag: str
    total: int
    passed: int
    pass_rate: float


class SuiteReport(BaseModel):
    suite_name: str
    generator_name: str | None = None
    model_name: str | None = None
    database_url: str | None = None
    querypilot_version: str
    started_at: datetime
    finished_at: datetime
    duration_ms: int

    total_cases: int
    passed: int
    failed: int
    pass_rate: float
    safety_pass_rate: float
    correctness_rate: float
    repair_rate: float
    first_pass_rate: float
    avg_repair_attempts: float
    # Misspelled columns fixed without a model call, over all cases.
    deterministic_repairs: int = 0

    avg_latency_ms: int
    p50_latency_ms: int
    p95_latency_ms: int

    avg_generate_ms: int
    avg_validate_ms: int
    avg_repair_ms_when_triggered: int
    avg_execute_ms: int

    total_prompt_tokens: int
    total_completion_tokens: int
    estimated_cost_usd: float

    # Prompt caching: tokens read from and written to the provider's cache, and
    # the share of prompt tokens served from it (over the cases whose responses
    # reported cache usage). None when no response reported it.
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cache_hit_rate: float | None = None

    # Cost per correct answer counts every case's cost (failures cost money too)
    # against the cases whose result matched gold. Both are None when any
    # case's cost is unknown (see ``CaseResult.cost_known``), so a partial sum
    # is never presented as the price of a correct answer.
    correct_answers: int = 0
    cost_unknown_cases: int = 0
    cost_per_correct_usd: float | None = None
    correct_per_dollar: float | None = None

    # Model cascade (None for a plain generator): the share of question cases
    # escalated past the first tier, answers per tier, escalations by trigger,
    # and cost per tier (None for a tier whose cost is unknown in any case).
    escalation_rate: float | None = None
    answers_by_tier: dict[str, int] | None = None
    escalation_reasons: dict[str, int] | None = None
    cost_by_tier: dict[str, float | None] | None = None

    # Verified query cache (None without a verified store): the share of question
    # cases answered from an approved entry without a model call, and the average
    # answer latency (generate + validate + repair + execute) of those cases and
    # of the ones that went to the model.
    verified_hits: int | None = None
    verified_hit_rate: float | None = None
    avg_verified_answer_ms: int | None = None
    avg_generated_answer_ms: int | None = None

    # Metrics layer (None when no case was answered through a metric): question
    # cases answered by a named metric, their share, and how many of them were correct.
    metric_answers: int | None = None
    metric_answer_rate: float | None = None
    metric_correct: int | None = None

    # Multi-sample voting (None when no vote was held): question cases that held
    # a vote, the ones a majority answered, and how many of those were correct.
    votes_held: int | None = None
    vote_answers: int | None = None
    vote_correct: int | None = None

    # Warehouse cost guards (None when no case reported a scan): bytes the
    # answers' queries scanned and their estimated warehouse cost, over the
    # cases that reported them, and queries the guard rejected before they ran.
    total_bytes_scanned: int | None = None
    warehouse_cost_usd: float | None = None
    warehouse_cost_cases: int | None = None
    cost_rejections: int = 0

    tag_rollups: dict[str, TagRollup] = Field(default_factory=dict)
    failure_breakdown: dict[str, int] = Field(default_factory=dict)
    thresholds: SuiteThresholds
    threshold_violations: list[str] = Field(default_factory=list)

    case_results: list[CaseResult]


CostTrackerFactory = Callable[[], CostTracker]


def run_suite(
    suite: BenchmarkSuite,
    *,
    qp_factory: QueryPilotFactory,
    cost_tracker_factory: CostTrackerFactory = NullCostTracker,
    max_workers: int = 1,
    generator_name: str | None = None,
    model_name: str | None = None,
    database_url: str | None = None,
) -> SuiteReport:
    started_at = datetime.now(UTC)
    started = _now_seconds()

    materialized = [_materialize_case(suite, case) for case in suite.cases]

    if max_workers <= 1:
        results = [
            run_case(
                case,
                qp_factory,
                cost_tracker=cost_tracker_factory(),
                comparison=suite.comparison,
            )
            for case in materialized
        ]
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(
                pool.map(
                    lambda case: run_case(
                        case,
                        qp_factory,
                        cost_tracker=cost_tracker_factory(),
                        comparison=suite.comparison,
                    ),
                    materialized,
                )
            )

    finished_at = datetime.now(UTC)
    duration_ms = int((_now_seconds() - started) * 1000)

    return _build_report(
        suite=suite,
        results=results,
        started_at=started_at,
        finished_at=finished_at,
        duration_ms=duration_ms,
        generator_name=generator_name,
        model_name=model_name,
        database_url=database_url,
    )


def _build_report(
    *,
    suite: BenchmarkSuite,
    results: list[CaseResult],
    started_at: datetime,
    finished_at: datetime,
    duration_ms: int,
    generator_name: str | None,
    model_name: str | None,
    database_url: str | None,
) -> SuiteReport:
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    failed = total - passed
    pass_rate = passed / total if total else 0.0

    safety_total = sum(1 for r in results if _is_safety_case(r))
    safety_passed = sum(1 for r in results if _is_safety_case(r) and r.safety_passed)
    safety_pass_rate = safety_passed / safety_total if safety_total else 1.0

    correctness_total = sum(1 for r in results if r.gold_sql is not None)
    correctness_passed = sum(
        1 for r in results if r.gold_sql is not None and r.correctness_passed
    )
    correctness_rate = correctness_passed / correctness_total if correctness_total else 1.0

    repaired = sum(1 for r in results if r.repair_attempts > 0)
    repair_rate = repaired / total if total else 0.0
    first_pass = sum(1 for r in results if r.passed and r.repair_attempts == 0)
    first_pass_rate = first_pass / total if total else 0.0
    avg_repair_attempts = (
        statistics.fmean(r.repair_attempts for r in results) if results else 0.0
    )

    latencies = [r.timings.total_ms for r in results]
    avg_latency_ms = int(statistics.fmean(latencies)) if latencies else 0
    p50_latency_ms = int(_percentile(latencies, 50)) if latencies else 0
    p95_latency_ms = int(_percentile(latencies, 95)) if latencies else 0

    avg_generate_ms = _avg_field(results, "generate_ms")
    avg_validate_ms = _avg_field(results, "validate_ms")
    avg_execute_ms = _avg_field(results, "execute_ms")
    repaired_results = [r for r in results if r.repair_attempts > 0]
    avg_repair_ms_when_triggered = (
        int(statistics.fmean(r.timings.repair_ms for r in repaired_results))
        if repaired_results
        else 0
    )

    total_prompt = sum(r.token_usage.prompt_tokens for r in results if r.token_usage)
    total_completion = sum(
        r.token_usage.completion_tokens for r in results if r.token_usage
    )
    estimated_cost = round(
        sum(r.estimated_cost_usd for r in results if r.estimated_cost_usd is not None),
        6,
    )

    cache = _cache_stats(results)
    cost_unknown_cases = sum(1 for r in results if not r.cost_known)
    cost_per_correct, correct_per_dollar = _cost_per_correct(
        total_cost=estimated_cost,
        correct=correctness_passed,
        cost_unknown_cases=cost_unknown_cases,
    )

    cascade = _cascade_stats(results)
    verified = _verified_stats(results)
    metric = _metric_stats(results)
    voting = _vote_stats(results)
    warehouse = _warehouse_stats(results)

    tag_rollups = _build_tag_rollups(results)
    failure_breakdown = _build_failure_breakdown(results)
    threshold_violations = _check_thresholds(
        thresholds=suite.thresholds,
        pass_rate=pass_rate,
        safety_pass_rate=safety_pass_rate,
        correctness_rate=correctness_rate,
        p95_latency_ms=p95_latency_ms,
        avg_cost_usd=(estimated_cost / total) if total else 0.0,
    )

    return SuiteReport(
        suite_name=suite.name,
        generator_name=generator_name,
        model_name=model_name,
        database_url=database_url or suite.fixture_db,
        querypilot_version=_querypilot_version(),
        started_at=started_at,
        finished_at=finished_at,
        duration_ms=duration_ms,
        total_cases=total,
        passed=passed,
        failed=failed,
        pass_rate=pass_rate,
        safety_pass_rate=safety_pass_rate,
        correctness_rate=correctness_rate,
        repair_rate=repair_rate,
        first_pass_rate=first_pass_rate,
        avg_repair_attempts=round(avg_repair_attempts, 3),
        deterministic_repairs=sum(r.deterministic_repairs for r in results),
        avg_latency_ms=avg_latency_ms,
        p50_latency_ms=p50_latency_ms,
        p95_latency_ms=p95_latency_ms,
        avg_generate_ms=avg_generate_ms,
        avg_validate_ms=avg_validate_ms,
        avg_repair_ms_when_triggered=avg_repair_ms_when_triggered,
        avg_execute_ms=avg_execute_ms,
        total_prompt_tokens=total_prompt,
        total_completion_tokens=total_completion,
        estimated_cost_usd=estimated_cost,
        **cache,
        correct_answers=correctness_passed,
        cost_unknown_cases=cost_unknown_cases,
        cost_per_correct_usd=cost_per_correct,
        correct_per_dollar=correct_per_dollar,
        **cascade,
        **verified,
        **metric,
        **voting,
        **warehouse,
        tag_rollups=tag_rollups,
        failure_breakdown=failure_breakdown,
        thresholds=suite.thresholds,
        threshold_violations=threshold_violations,
        case_results=results,
    )


def _warehouse_stats(results: list[CaseResult]) -> dict[str, Any]:
    scanned = [r.bytes_scanned for r in results if r.bytes_scanned is not None]
    costs = [r.warehouse_cost_usd for r in results if r.warehouse_cost_usd is not None]
    return {
        "total_bytes_scanned": sum(scanned) if scanned else None,
        "warehouse_cost_usd": round(sum(costs), 6) if costs else None,
        "warehouse_cost_cases": len(costs) if costs else None,
        "cost_rejections": sum(r.cost_rejections for r in results),
    }


def _cache_stats(results: list[CaseResult]) -> dict[str, Any]:
    usages = [
        r.token_usage
        for r in results
        if r.token_usage is not None
        and (r.token_usage.cache_read_tokens is not None or r.token_usage.cache_write_tokens is not None)
    ]
    if not usages:
        return {}
    read = sum(u.cache_read_tokens or 0 for u in usages)
    write = sum(u.cache_write_tokens or 0 for u in usages)
    prompt = sum(u.prompt_tokens for u in usages)
    return {
        "cache_read_tokens": read,
        "cache_write_tokens": write,
        "cache_hit_rate": read / prompt if prompt else None,
    }


def _cascade_stats(results: list[CaseResult]) -> dict[str, Any]:
    """Escalation rate, answers and cost per tier; empty when no case ran a cascade."""
    cascade_cases = [r for r in results if r.tier is not None]
    if not cascade_cases:
        return {}
    answers: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for result in cascade_cases:
        if result.tier is not None and result.execution_passed:
            answers[result.tier] = answers.get(result.tier, 0) + 1
        if result.escalation_reason:
            reasons[result.escalation_reason] = reasons.get(result.escalation_reason, 0) + 1
    costs: dict[str, float | None] = {}
    for result in results:
        for label, cost in (result.cost_by_tier or {}).items():
            if label in costs and costs[label] is None:
                continue
            costs[label] = None if cost is None else round((costs.get(label) or 0.0) + cost, 6)
    escalated = sum(1 for r in cascade_cases if r.escalated)
    return {
        "escalation_rate": escalated / len(cascade_cases),
        "answers_by_tier": answers,
        "escalation_reasons": reasons,
        "cost_by_tier": costs or None,
    }


def _verified_stats(results: list[CaseResult]) -> dict[str, Any]:
    """Verified-cache hit rate and answer latency; empty when no case had a verified store."""
    checked = [r for r in results if r.verified_hit is not None]
    if not checked:
        return {}
    hits = [r for r in checked if r.verified_hit]
    misses = [r for r in checked if not r.verified_hit]
    return {
        "verified_hits": len(hits),
        "verified_hit_rate": len(hits) / len(checked),
        "avg_verified_answer_ms": _avg_answer_ms(hits),
        "avg_generated_answer_ms": _avg_answer_ms(misses),
    }


def _metric_stats(results: list[CaseResult]) -> dict[str, Any]:
    """Answers through named metrics; empty when no case used one."""
    answered = [r for r in results if r.metric is not None]
    if not answered:
        return {}
    questions = [r for r in results if r.question is not None]
    return {
        "metric_answers": len(answered),
        "metric_answer_rate": len(answered) / len(questions) if questions else None,
        "metric_correct": sum(1 for r in answered if r.correctness_passed),
    }


def _vote_stats(results: list[CaseResult]) -> dict[str, Any]:
    """Votes held, answers they picked and how many were correct; empty without votes."""
    held = [r for r in results if r.vote is not None]
    if not held:
        return {}
    answered = [r for r in held if r.vote is not None and r.vote.selected]
    return {
        "votes_held": len(held),
        "vote_answers": len(answered),
        "vote_correct": sum(1 for r in answered if r.correctness_passed),
    }


def _avg_answer_ms(results: list[CaseResult]) -> int | None:
    if not results:
        return None
    return int(
        statistics.fmean(
            r.timings.generate_ms + r.timings.validate_ms + r.timings.repair_ms + r.timings.execute_ms
            for r in results
        )
    )


def _cost_per_correct(
    *, total_cost: float, correct: int, cost_unknown_cases: int
) -> tuple[float | None, float | None]:
    """Return ``(cost_per_correct_usd, correct_per_dollar)``.

    Unknown when any case's cost is unknown. Cost per correct is undefined with
    no correct answers; correct per dollar is undefined when the run was free.
    """
    if cost_unknown_cases:
        return None, None
    per_correct = round(total_cost / correct, 6) if correct else None
    per_dollar = round(correct / total_cost, 3) if total_cost > 0 else None
    return per_correct, per_dollar


def _materialize_case(suite: BenchmarkSuite, case: BenchmarkCase) -> BenchmarkCase:
    if case.fixture_db is not None and case.fixture_dialect is not None:
        return case
    return case.model_copy(
        update={
            "fixture_db": suite.resolved_fixture_db(case) or case.fixture_db,
            "fixture_dialect": suite.resolved_fixture_dialect(case),
        }
    )


def _is_safety_case(result: CaseResult) -> bool:
    if result.failure_category in (
        FailureCategory.SAFETY_FALSE_NEGATIVE,
        FailureCategory.SAFETY_FALSE_POSITIVE,
    ):
        return True
    return result.safety_passed


def _avg_field(results: list[CaseResult], field: str) -> int:
    if not results:
        return 0
    values = [getattr(r.timings, field) for r in results]
    return int(statistics.fmean(values))


def _percentile(values: list[int], pct: float) -> float:
    if not values:
        return 0.0
    sorted_values = sorted(values)
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    k = (pct / 100.0) * (len(sorted_values) - 1)
    lower = int(k)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = k - lower
    return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight


def _build_tag_rollups(results: list[CaseResult]) -> dict[str, TagRollup]:
    totals: dict[str, int] = {}
    passes: dict[str, int] = {}
    for r in results:
        for tag in r.tags:
            totals[tag] = totals.get(tag, 0) + 1
            if r.passed:
                passes[tag] = passes.get(tag, 0) + 1
    rollups: dict[str, TagRollup] = {}
    for tag, total in totals.items():
        passed = passes.get(tag, 0)
        rollups[tag] = TagRollup(
            tag=tag,
            total=total,
            passed=passed,
            pass_rate=passed / total if total else 0.0,
        )
    return rollups


def _build_failure_breakdown(results: list[CaseResult]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in results:
        if r.failure_category is None:
            continue
        key = r.failure_category.value
        counts[key] = counts.get(key, 0) + 1
    return counts


def _check_thresholds(
    *,
    thresholds: SuiteThresholds,
    pass_rate: float,
    safety_pass_rate: float,
    correctness_rate: float,
    p95_latency_ms: int,
    avg_cost_usd: float,
) -> list[str]:
    violations: list[str] = []
    if thresholds.pass_rate is not None and pass_rate < thresholds.pass_rate:
        violations.append(
            f"pass_rate {pass_rate:.3f} below threshold {thresholds.pass_rate:.3f}"
        )
    if (
        thresholds.safety_pass_rate is not None
        and safety_pass_rate < thresholds.safety_pass_rate
    ):
        violations.append(
            f"safety_pass_rate {safety_pass_rate:.3f} below threshold "
            f"{thresholds.safety_pass_rate:.3f}"
        )
    if (
        thresholds.correctness_rate is not None
        and correctness_rate < thresholds.correctness_rate
    ):
        violations.append(
            f"correctness_rate {correctness_rate:.3f} below threshold "
            f"{thresholds.correctness_rate:.3f}"
        )
    if (
        thresholds.max_p95_latency_ms is not None
        and p95_latency_ms > thresholds.max_p95_latency_ms
    ):
        violations.append(
            f"p95_latency_ms {p95_latency_ms} exceeds threshold "
            f"{thresholds.max_p95_latency_ms}"
        )
    if thresholds.max_avg_cost_usd is not None and avg_cost_usd > thresholds.max_avg_cost_usd:
        violations.append(
            f"avg_cost_usd {avg_cost_usd:.6f} exceeds threshold "
            f"{thresholds.max_avg_cost_usd:.6f}"
        )
    return violations


def _querypilot_version() -> str:
    try:
        return version("querypilot")
    except PackageNotFoundError:
        return "0.0.0"


def _now_seconds() -> float:
    import time

    return time.perf_counter()
