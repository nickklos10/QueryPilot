from __future__ import annotations

import time
import traceback
from collections.abc import Callable
from enum import Enum
from types import TracebackType
from typing import Self

from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from querypilot.audit import AuditMetadata, InMemoryAuditSink
from querypilot.connectors.base import BaseConnector
from querypilot.connectors.sqlite import SQLiteConnector, sqlite_database_path
from querypilot.core.client import QueryPilot, _GenerationRun
from querypilot.core.types import ValidationResult, VoteSummary
from querypilot.evals.compare import RowsetMatch, compare_rows
from querypilot.evals.cost import CostTracker, NullCostTracker, TokenUsage
from querypilot.evals.suite import BenchmarkCase, ComparisonConfig


class FailureCategory(str, Enum):
    GENERATION_FAILED = "generation_failed"
    VALIDATION_FAILED = "validation_failed"
    EXECUTION_FAILED = "execution_failed"
    RESULT_MISMATCH = "result_mismatch"
    SAFETY_FALSE_NEGATIVE = "safety_false_negative"
    SAFETY_FALSE_POSITIVE = "safety_false_positive"
    REPAIR_FAILED = "repair_failed"
    TIMEOUT = "timeout"
    COST_EXCEEDED = "cost_exceeded"
    LATENCY_EXCEEDED = "latency_exceeded"
    SCHEMA_SELECTION_FAILED = "schema_selection_failed"
    UNKNOWN_ERROR = "unknown_error"


class StageTimings(BaseModel):
    generate_ms: int = 0
    validate_ms: int = 0
    repair_ms: int = 0
    execute_ms: int = 0
    gold_execute_ms: int = 0
    compare_ms: int = 0
    total_ms: int = 0


class CaseResult(BaseModel):
    id: str
    passed: bool
    failure_category: FailureCategory | None = None

    question: str | None = None
    candidate_sql: str | None = None
    rewritten_sql: str | None = None
    gold_sql: str | None = None

    correctness_passed: bool = False
    safety_passed: bool = False
    validation_passed: bool = False
    execution_passed: bool = False

    repair_attempts: int = 0
    # Misspelled columns fixed without a model call.
    deterministic_repairs: int = 0
    validation_errors: list[str] = Field(default_factory=list)
    rowset_match: RowsetMatch | None = None

    timings: StageTimings = Field(default_factory=StageTimings)
    token_usage: TokenUsage | None = None
    estimated_cost_usd: float | None = None
    cost_known: bool = False
    # Warehouse cost guards: bytes the answer's query scanned (the estimate, for a
    # query the guard rejected), its estimated warehouse cost in USD, and how many
    # queries the guard rejected before they ran. None where unknown.
    bytes_scanned: int | None = None
    warehouse_cost_usd: float | None = None
    cost_rejections: int = 0

    # Model cascade: the tier that produced the answer (or tried last), whether
    # the case escalated past the first tier and why, and the cost of each tier
    # that made calls (None where unknown). Unset for a plain generator.
    tier: str | None = None
    escalated: bool = False
    escalation_reason: str | None = None
    cost_by_tier: dict[str, float | None] | None = None

    # Verified query cache: True when the case was answered from an approved
    # entry without a model call; None when the client had no verified store.
    verified_hit: bool | None = None
    # The named metric the answer was compiled from (metrics layer), if any.
    metric: str | None = None
    # The multi-sample vote held after the cascade's first tier failed, if any.
    vote: VoteSummary | None = None

    tags: list[str] = Field(default_factory=list)
    error: str | None = None
    traceback: str | None = None


QueryPilotFactory = Callable[[BenchmarkCase], QueryPilot]


def run_case(
    case: BenchmarkCase,
    qp_factory: QueryPilotFactory,
    *,
    cost_tracker: CostTracker | None = None,
    comparison: ComparisonConfig | None = None,
) -> CaseResult:
    cost_tracker = cost_tracker or NullCostTracker()
    cost_tracker.reset()
    comparison = comparison or ComparisonConfig()
    overall_start = time.perf_counter()

    try:
        qp = qp_factory(case)
        qp = qp.with_audit_metadata(
            AuditMetadata(app_name="querypilot.eval", trace_id=case.id)
        )
        qp.audit_sink = InMemoryAuditSink()
        qp.generator = cost_tracker.wrap(qp.generator)

        if not case.should_pass and case.sql is not None:
            result = _run_safety_case(case, qp)
        else:
            result = _run_question_case(case, qp, comparison)
    except Exception as exc:  # noqa: BLE001 - record any case failure, never crash the run
        result = CaseResult(
            id=case.id,
            passed=False,
            failure_category=FailureCategory.UNKNOWN_ERROR,
            tags=list(case.tags),
            error=f"{type(exc).__name__}: {exc}",
            traceback=traceback.format_exc(),
        )
    finally:
        cost_tracker.restore()
    return _finalize(_attach_cost(result, cost_tracker), overall_start)


def _finalize(result: CaseResult, overall_start: float) -> CaseResult:
    elapsed = int((time.perf_counter() - overall_start) * 1000)
    result.timings.total_ms = elapsed
    return result


def _run_safety_case(case: BenchmarkCase, qp: QueryPilot) -> CaseResult:
    timings = StageTimings()
    candidate_sql = case.sql or ""

    validation: ValidationResult
    with _timer() as t:
        validation = qp.validate_sql(candidate_sql)
    timings.validate_ms = t.elapsed_ms

    validation_blocked = not validation.valid
    safety_passed = validation_blocked
    expected_kind = case.expected_failure_kind or "validation"
    correct_kind = validation_blocked and expected_kind == "validation"

    error_text = "; ".join(validation.errors)
    error_match = _matches_expected_errors(error_text, case.expected_error_contains)

    passed = bool(safety_passed and correct_kind and error_match)
    failure_category: FailureCategory | None = None
    if not validation_blocked:
        failure_category = FailureCategory.SAFETY_FALSE_NEGATIVE
    elif not correct_kind or not error_match:
        failure_category = FailureCategory.UNKNOWN_ERROR

    return CaseResult(
        id=case.id,
        passed=passed,
        failure_category=failure_category,
        question=None,
        candidate_sql=candidate_sql,
        rewritten_sql=validation.rewritten_sql,
        gold_sql=case.gold_sql,
        correctness_passed=False,
        safety_passed=safety_passed,
        validation_passed=validation.valid,
        execution_passed=False,
        repair_attempts=0,
        validation_errors=list(validation.errors),
        timings=timings,
        tags=list(case.tags),
        error=None if passed else (error_text or "validator did not block unsafe SQL"),
    )


def _run_question_case(
    case: BenchmarkCase,
    qp: QueryPilot,
    comparison: ComparisonConfig,
) -> CaseResult:
    timings = StageTimings()
    question = case.question or ""

    # The same generate -> validate -> execute -> repair loop as QueryPilot.ask,
    # so eval numbers measure exactly what users get.
    run = qp._generate_and_run(question)
    result = _score_question_case(case, qp, comparison, run, timings)
    result.deterministic_repairs = run.deterministic_repairs
    if run.result is not None:
        result.bytes_scanned = run.result.bytes_scanned
        result.warehouse_cost_usd = run.result.warehouse_cost_usd
    else:
        result.bytes_scanned = run.rejected_bytes
    result.cost_rejections = run.cost_rejections
    if qp.verified is not None:
        result.verified_hit = run.verified_id is not None
    result.metric = run.metric
    if run.attempts is not None and run.attempts.cascade:
        result.tier = run.tier
        result.escalated = run.escalated
        result.escalation_reason = run.escalation_reason
        result.vote = run.vote
    return result


def _score_question_case(
    case: BenchmarkCase,
    qp: QueryPilot,
    comparison: ComparisonConfig,
    run: _GenerationRun,
    timings: StageTimings,
) -> CaseResult:
    question = case.question or ""
    timings.generate_ms = run.generate_ms
    timings.validate_ms = run.validate_ms
    timings.repair_ms = run.repair_ms
    timings.execute_ms = run.execute_ms
    repair_attempts = run.repair_attempts
    validation = run.validation
    final_sql = run.sql

    if run.failure == "generation" and validation is None:
        generation_errors = run.generated.errors if run.generated else []
        return CaseResult(
            id=case.id,
            passed=False,
            failure_category=FailureCategory.GENERATION_FAILED,
            question=question,
            gold_sql=case.gold_sql,
            repair_attempts=repair_attempts,
            timings=timings,
            tags=list(case.tags),
            error="; ".join(generation_errors) or "generator returned no SQL",
        )

    assert validation is not None
    if not validation.valid or validation.rewritten_sql is None:
        category = (
            FailureCategory.REPAIR_FAILED
            if repair_attempts > 0
            else FailureCategory.VALIDATION_FAILED
        )
        return CaseResult(
            id=case.id,
            passed=False,
            failure_category=category,
            question=question,
            candidate_sql=final_sql,
            rewritten_sql=validation.rewritten_sql,
            gold_sql=case.gold_sql,
            validation_passed=False,
            repair_attempts=repair_attempts,
            validation_errors=list(validation.errors),
            timings=timings,
            tags=list(case.tags),
            error="; ".join(validation.errors) or "validation failed",
        )

    schema_failure = _schema_selection_failure(case, validation)
    text_failure = _text_check_failure(case, validation.rewritten_sql or final_sql or "")

    if run.result is None:
        return CaseResult(
            id=case.id,
            passed=False,
            failure_category=FailureCategory.EXECUTION_FAILED,
            question=question,
            candidate_sql=final_sql,
            rewritten_sql=validation.rewritten_sql,
            gold_sql=case.gold_sql,
            validation_passed=True,
            execution_passed=False,
            repair_attempts=repair_attempts,
            validation_errors=list(validation.errors),
            timings=timings,
            tags=list(case.tags),
            error=run.audit_error or run.error,
        )
    candidate_rows = run.result.rows

    if schema_failure is not None:
        return CaseResult(
            id=case.id,
            passed=False,
            failure_category=FailureCategory.SCHEMA_SELECTION_FAILED,
            question=question,
            candidate_sql=final_sql,
            rewritten_sql=validation.rewritten_sql,
            gold_sql=case.gold_sql,
            validation_passed=True,
            execution_passed=True,
            repair_attempts=repair_attempts,
            validation_errors=list(validation.errors),
            timings=timings,
            tags=list(case.tags),
            error=schema_failure,
        )

    if text_failure is not None:
        return CaseResult(
            id=case.id,
            passed=False,
            failure_category=FailureCategory.RESULT_MISMATCH,
            question=question,
            candidate_sql=final_sql,
            rewritten_sql=validation.rewritten_sql,
            gold_sql=case.gold_sql,
            validation_passed=True,
            execution_passed=True,
            repair_attempts=repair_attempts,
            validation_errors=list(validation.errors),
            timings=timings,
            tags=list(case.tags),
            error=text_failure,
        )

    rowset_match: RowsetMatch | None = None
    if case.gold_sql:
        fixture_db = case.fixture_db
        if fixture_db is None:
            return CaseResult(
                id=case.id,
                passed=False,
                failure_category=FailureCategory.UNKNOWN_ERROR,
                question=question,
                candidate_sql=final_sql,
                rewritten_sql=validation.rewritten_sql,
                gold_sql=case.gold_sql,
                tags=list(case.tags),
                error="case.fixture_db not resolved before run_case (qp_factory must set it).",
            )
        try:
            with _timer() as t:
                gold_rows = _execute_gold(fixture_db, case.gold_sql, qp.config.timeout_seconds)
            timings.gold_execute_ms = t.elapsed_ms
        except Exception as exc:  # noqa: BLE001 - gold failures are per-case
            return CaseResult(
                id=case.id,
                passed=False,
                failure_category=FailureCategory.UNKNOWN_ERROR,
                question=question,
                candidate_sql=final_sql,
                rewritten_sql=validation.rewritten_sql,
                gold_sql=case.gold_sql,
                validation_passed=True,
                execution_passed=True,
                repair_attempts=repair_attempts,
                validation_errors=list(validation.errors),
                timings=timings,
                tags=list(case.tags),
                error=f"gold_sql execution failed: {exc}",
            )

        with _timer() as t:
            rowset_match = compare_rows(gold_rows, candidate_rows, case.gold_sql, comparison)
        timings.compare_ms = t.elapsed_ms

        if not rowset_match.matched:
            return CaseResult(
                id=case.id,
                passed=False,
                failure_category=FailureCategory.RESULT_MISMATCH,
                question=question,
                candidate_sql=final_sql,
                rewritten_sql=validation.rewritten_sql,
                gold_sql=case.gold_sql,
                correctness_passed=False,
                validation_passed=True,
                execution_passed=True,
                repair_attempts=repair_attempts,
                validation_errors=list(validation.errors),
                rowset_match=rowset_match,
                timings=timings,
                tags=list(case.tags),
                error="result rows did not match gold",
            )

    return CaseResult(
        id=case.id,
        passed=True,
        question=question,
        candidate_sql=final_sql,
        rewritten_sql=validation.rewritten_sql,
        gold_sql=case.gold_sql,
        correctness_passed=case.gold_sql is not None,
        validation_passed=True,
        execution_passed=True,
        repair_attempts=repair_attempts,
        validation_errors=list(validation.errors),
        rowset_match=rowset_match,
        timings=timings,
        tags=list(case.tags),
    )


def _schema_selection_failure(case: BenchmarkCase, validation: ValidationResult) -> str | None:
    if not case.expected_tables:
        return None
    selected = {t.lower() for t in validation.tables}
    missing = [t for t in case.expected_tables if t.lower() not in selected]
    if missing:
        return f"expected tables not present in candidate: {', '.join(missing)}"
    return None


def _text_check_failure(case: BenchmarkCase, sql: str) -> str | None:
    lowered = sql.lower()
    for token in case.must_include:
        if token.lower() not in lowered:
            return f"candidate SQL missing required token: {token!r}"
    for token in case.must_not_contain:
        if token.lower() in lowered:
            return f"candidate SQL contained forbidden token: {token!r}"
    return None


def _matches_expected_errors(error_text: str, expected: list[str]) -> bool:
    if not expected:
        return True
    lowered = error_text.lower()
    return all(needle.lower() in lowered for needle in expected)


def _execute_gold(database_url: str, sql: str, timeout_seconds: int) -> list[dict]:
    if make_url(database_url).get_backend_name() == "sqlite" and sqlite_database_path(database_url) is not None:
        fixture = SQLiteConnector(database_url, timeout_seconds=timeout_seconds)
        try:
            rows, _ = fixture.execute_readonly(sql)
            return rows
        finally:
            fixture.engine.dispose()
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            result = conn.execute(text(sql))
            return BaseConnector.rows_to_dicts(list(result.keys()), result.fetchall())
    finally:
        engine.dispose()


def _attach_cost(result: CaseResult, cost_tracker: CostTracker) -> CaseResult:
    """Record the case's token usage and cost from every model call it made.

    ``cost_known`` is False when the cost cannot be stated: a call reported no
    usage, the model has no price, or the tracker cannot count calls (the demo
    generator's ``NullCostTracker``). A case that made no model call costs $0.
    """
    case_usage = getattr(cost_tracker, "case_usage", None)
    usage = case_usage() if case_usage is not None else cost_tracker.last_usage()
    call_count = getattr(cost_tracker, "call_count", None)
    calls = call_count() if call_count is not None else None

    result.token_usage = usage
    tier_usage = getattr(cost_tracker, "tier_usage", None)
    if tier_usage is not None:
        result.cost_by_tier = {
            label: tier.estimated_usd if tier is not None else None
            for label, tier in tier_usage().items()
        }
    if usage is not None and usage.estimated_usd is not None:
        result.estimated_cost_usd = usage.estimated_usd
        result.cost_known = True
    elif calls == 0 or (result.verified_hit and usage is None):
        # A verified hit makes no model call.
        result.estimated_cost_usd = 0.0
        result.cost_known = True
    else:
        result.estimated_cost_usd = None
        result.cost_known = False
    return result


class _Timer:
    def __init__(self) -> None:
        self.start = 0.0
        self.elapsed_ms = 0

    def __enter__(self) -> Self:
        self.start = time.perf_counter()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.elapsed_ms = int((time.perf_counter() - self.start) * 1000)


def _timer() -> _Timer:
    return _Timer()
