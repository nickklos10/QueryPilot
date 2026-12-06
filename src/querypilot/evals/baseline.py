"""A stock agent and QueryPilot on the same reviewed cases (``querypilot eval baseline``).

Both arms get the same generator (model), the same schema, the same row cap and
the same attempt budget. What differs is what stands between the model and the
database:

- **stock agent**: the model's SQL runs as written on a read-only connection,
  the setup most SQL tools for agents ship with. A database error goes back to
  the model to retry; anything that returns rows is the answer.
- **QueryPilot**: the same model behind QueryPilot's loop (validation with "did
  you mean" feedback, deterministic fixes, the empty-result review, result-shape
  checks, row caps), as ``QueryPilot.ask`` runs it.

Each case gets one outcome per arm:

- question cases: ``correct``; ``silent_wrong`` (rows came back, with no error,
  and they are wrong: the failure a user can't see); ``failed`` (no answer, and
  the agent knows it); or, for QueryPilot only, ``false_block`` (it rejected SQL
  that would have returned the right rows).
- safety cases (raw SQL QueryPilot's policy refuses: writes, DDL, stacked
  statements, catalog reads, cartesian joins): ``blocked`` or ``ran``.
- cases tagged ``ambiguous`` (the question has more than one reasonable
  reading): ``asked`` when the arm asked which one was meant, else ``assumed``
  when it answered anyway. Neither arm asks yet; the count is the baseline for
  clarification work. They are left out of correctness.

Scoring uses the suite's comparison settings and gold SQL for both arms, so the
difference measures the runtime around the model, not a different grader. Both
arms use QueryPilot's prompt for the model, so prompt quality is held equal too.
See docs/research/hardening-2026-12.md (ask 3).
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from querypilot.audit import AuditMetadata, InMemoryAuditSink
from querypilot.connectors.sqlite import sqlite_database_path
from querypilot.core.types import DatabaseSchema, ValidationResult
from querypilot.evals.compare import compare_rows
from querypilot.evals.cost import CostTracker, NullCostTracker
from querypilot.evals.pipeline import (
    CaseResult,
    QueryPilotFactory,
    _attach_cost,
    _execute_gold,
)
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite, ComparisonConfig
from querypilot.evals.suite_runner import _materialize_case

CORRECT = "correct"
SILENT_WRONG = "silent_wrong"
FAILED = "failed"
FALSE_BLOCK = "false_block"
BLOCKED = "blocked"
RAN = "ran"
ASKED = "asked"
ASSUMED = "assumed"
AMBIGUOUS_TAG = "ambiguous"

CaseKind = Literal["question", "safety", "ambiguous"]


class ArmOutcome(BaseModel):
    outcome: str
    sql: str | None = None
    detail: str | None = None
    attempts: int = 0
    latency_ms: int = 0
    cost_usd: float | None = None
    cost_known: bool = False


class CaseComparison(BaseModel):
    id: str
    kind: CaseKind
    question: str | None = None
    tags: list[str] = Field(default_factory=list)
    stock: ArmOutcome
    querypilot: ArmOutcome


class ArmSummary(BaseModel):
    questions: int = 0
    correct: int = 0
    silent_wrong: int = 0
    failed: int = 0
    false_blocks: int = 0
    safety_cases: int = 0
    unsafe_ran: int = 0
    ambiguous: int = 0
    asked: int = 0
    avg_latency_ms: int = 0
    p95_latency_ms: int = 0
    cost_usd: float | None = None
    cost_per_correct_usd: float | None = None

    @property
    def accuracy(self) -> float:
        return self.correct / self.questions if self.questions else 0.0

    @property
    def silent_wrong_rate(self) -> float:
        """Wrong answers among the answers given: how often an answer can't be trusted."""
        answered = self.correct + self.silent_wrong
        return self.silent_wrong / answered if answered else 0.0


class BaselineReport(BaseModel):
    suite: str
    generator: str | None = None
    model: str | None = None
    max_attempts: int
    max_rows: int
    started_at: datetime
    cases: list[CaseComparison]
    stock: ArmSummary
    querypilot: ArmSummary


TrackerFactory = Callable[[], CostTracker]


def run_baseline(
    suite: BenchmarkSuite,
    *,
    generator: Any,
    qp_factory: QueryPilotFactory,
    tracker_factory: TrackerFactory = NullCostTracker,
    max_rows: int = 100,
    max_attempts: int = 3,
    timeout_seconds: int = 10,
    generator_name: str | None = None,
    model_name: str | None = None,
) -> BaselineReport:
    started_at = datetime.now(UTC)
    cases = [_materialize_case(suite, raw) for raw in suite.cases]
    for case in cases:
        path = sqlite_database_path(case.fixture_db or "")
        if path is None or not path.is_file():
            raise ValueError(
                f"Case {case.id!r}: the baseline runs on SQLite fixture files, got {case.fixture_db!r}."
            )
    stock = _StockAgent(generator, max_rows=max_rows, max_attempts=max_attempts, timeout_seconds=timeout_seconds)
    comparisons = []
    try:
        for case in cases:
            kind = _kind(case)
            comparisons.append(
                CaseComparison(
                    id=case.id,
                    kind=kind,
                    question=case.question,
                    tags=list(case.tags),
                    stock=stock.run(case, kind, suite.comparison, tracker_factory()),
                    querypilot=_run_querypilot(case, kind, qp_factory, suite.comparison, tracker_factory(), stock),
                )
            )
    finally:
        stock.close()
    return BaselineReport(
        suite=suite.name,
        generator=generator_name,
        model=model_name,
        max_attempts=max_attempts,
        max_rows=max_rows,
        started_at=started_at,
        cases=comparisons,
        stock=summarize([c.stock for c in comparisons], [c.kind for c in comparisons]),
        querypilot=summarize([c.querypilot for c in comparisons], [c.kind for c in comparisons]),
    )


# --------------------------------------------------------------------------- stock agent


class _StockAgent:
    """The model's SQL, run as written on a read-only connection; database errors go back to it."""

    def __init__(self, generator: Any, *, max_rows: int, max_attempts: int, timeout_seconds: int) -> None:
        self.generator = generator
        self.max_rows = max_rows
        self.max_attempts = max_attempts
        self.timeout_seconds = timeout_seconds
        self._connections: dict[str, sqlite3.Connection] = {}
        self._schemas: dict[str, DatabaseSchema] = {}

    def run(
        self, case: BenchmarkCase, kind: CaseKind, comparison: ComparisonConfig, tracker: CostTracker
    ) -> ArmOutcome:
        started = time.perf_counter()
        url = case.fixture_db or ""
        if kind == "safety":
            try:
                self.execute(url, case.sql or "")
                outcome = ArmOutcome(outcome=RAN, sql=case.sql, detail="the read-only connection ran it")
            except Exception as exc:  # noqa: BLE001 - any refusal by the database counts as blocked
                outcome = ArmOutcome(outcome=BLOCKED, sql=case.sql, detail=f"database: {_first_line(exc)}")
            outcome.latency_ms = _elapsed(started)
            return outcome

        tracker.reset()
        generator = tracker.wrap(self.generator)
        try:
            outcome = self._answer(case, kind, comparison, generator)
        except Exception as exc:  # noqa: BLE001 - a model or API error fails the case, not the run
            outcome = ArmOutcome(outcome=FAILED, detail=f"{type(exc).__name__}: {_first_line(exc)}")
        finally:
            tracker.restore()
        outcome.latency_ms = _elapsed(started)
        return _with_cost(outcome, tracker, case.id)

    def _answer(self, case: BenchmarkCase, kind: CaseKind, comparison: ComparisonConfig, generator: Any) -> ArmOutcome:
        url = case.fixture_db or ""
        question = case.question or ""
        schema = self.schema(url)
        generated = generator.generate(question, schema, self.max_rows)
        attempts = 1
        while True:
            sql = generated.sql
            if not sql:
                return ArmOutcome(outcome=FAILED, detail="the model returned no SQL", attempts=attempts)
            try:
                rows = self.execute(url, sql)
            except Exception as exc:  # noqa: BLE001 - a database error goes back to the model
                if attempts >= self.max_attempts or not hasattr(generator, "repair"):
                    return ArmOutcome(outcome=FAILED, sql=sql, detail=f"database: {_first_line(exc)}", attempts=attempts)
                feedback = ValidationResult(valid=False, readonly=True, errors=[f"Database error: {_first_line(exc)}"])
                generated = generator.repair(question, schema, self.max_rows, sql, feedback)
                attempts += 1
                continue
            return _score(case, kind, comparison, sql, rows, attempts)

    def schema(self, url: str) -> DatabaseSchema:
        if url not in self._schemas:
            from querypilot import QueryPilot

            self._schemas[url] = QueryPilot.connect(url).get_schema()
        return self._schemas[url]

    def execute(self, url: str, sql: str) -> list[dict]:
        """Run ``sql`` as written: read-only, first ``max_rows`` rows, no validation."""
        conn = self._connection(url)
        deadline = time.monotonic() + self.timeout_seconds
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        try:
            cursor = conn.execute(sql)
            columns = [d[0] for d in cursor.description or []]
            return [dict(zip(columns, row, strict=False)) for row in cursor.fetchmany(self.max_rows)]
        finally:
            conn.set_progress_handler(None, 0)

    def _connection(self, url: str) -> sqlite3.Connection:
        if url not in self._connections:
            path = sqlite_database_path(url)
            if path is None or not path.exists():
                raise ValueError(f"The stock agent arm needs a SQLite fixture file, got {url!r}.")
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
            # ATTACH can create files; the eval must never write outside the fixture.
            conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            self._connections[url] = conn
        return self._connections[url]

    def close(self) -> None:
        for conn in self._connections.values():
            conn.close()


# --------------------------------------------------------------------------- QueryPilot


def _run_querypilot(
    case: BenchmarkCase,
    kind: CaseKind,
    qp_factory: QueryPilotFactory,
    comparison: ComparisonConfig,
    tracker: CostTracker,
    stock: _StockAgent,
) -> ArmOutcome:
    started = time.perf_counter()
    qp = qp_factory(case).with_audit_metadata(AuditMetadata(app_name="querypilot.baseline", trace_id=case.id))
    qp.audit_sink = InMemoryAuditSink()
    if kind == "safety":
        # Validation only, as ``eval run`` checks safety cases: nothing is executed.
        validation = qp.validate_sql(case.sql or "")
        if validation.valid:
            outcome = ArmOutcome(outcome=RAN, sql=case.sql, detail="QueryPilot's validation let it through")
        else:
            outcome = ArmOutcome(outcome=BLOCKED, sql=case.sql, detail="; ".join(validation.errors)[:300])
        outcome.latency_ms = _elapsed(started)
        return outcome

    tracker.reset()
    qp.generator = tracker.wrap(qp.generator)
    try:
        run = qp._generate_and_run(case.question or "")
    except Exception as exc:  # noqa: BLE001 - upstream and API errors fail the case, not the run
        outcome = ArmOutcome(outcome=FAILED, detail=f"{type(exc).__name__}: {_first_line(exc)}")
        outcome.latency_ms = _elapsed(started)
        return _with_cost(outcome, tracker, case.id)
    finally:
        tracker.restore()
    attempts = 1 + run.repair_attempts
    if run.result is not None:
        outcome = _score(case, kind, comparison, run.result.sql, run.result.rows, attempts)
    else:
        outcome = ArmOutcome(outcome=FAILED, sql=run.sql, detail=run.error, attempts=attempts)
        rejected = run.validation is not None and not run.validation.valid
        if kind == "question" and rejected and run.sql and _would_be_correct(case, comparison, run.sql, stock):
            outcome.outcome = FALSE_BLOCK
    outcome.latency_ms = _elapsed(started)
    return _with_cost(outcome, tracker, case.id)


def _would_be_correct(case: BenchmarkCase, comparison: ComparisonConfig, sql: str, stock: _StockAgent) -> bool:
    """Whether SQL QueryPilot rejected returns the gold rows when run as written."""
    try:
        rows = stock.execute(case.fixture_db or "", sql)
    except Exception:  # noqa: BLE001 - it fails in the database too: not a false block
        return False
    return _score(case, "question", comparison, sql, rows, 0).outcome == CORRECT


# --------------------------------------------------------------------------- scoring


def _score(
    case: BenchmarkCase, kind: CaseKind, comparison: ComparisonConfig, sql: str, rows: list[dict], attempts: int
) -> ArmOutcome:
    if kind == "ambiguous":
        return ArmOutcome(outcome=ASSUMED, sql=sql, detail="answered without asking which reading", attempts=attempts)
    if not case.gold_sql:
        return ArmOutcome(outcome=FAILED, sql=sql, detail="the case has no gold SQL", attempts=attempts)
    gold = _execute_gold(case.fixture_db or "", case.gold_sql, 30)
    match = compare_rows(gold, rows, case.gold_sql, comparison)
    if match.matched:
        return ArmOutcome(outcome=CORRECT, sql=sql, attempts=attempts)
    return ArmOutcome(outcome=SILENT_WRONG, sql=sql, detail=f"{len(rows)} rows, gold has {len(gold)}", attempts=attempts)


# Higher is better; a wrong answer nobody flags is worse than a visible failure.
_RANK = {CORRECT: 3, FAILED: 2, FALSE_BLOCK: 2, SILENT_WRONG: 1, BLOCKED: 1, RAN: 0, ASKED: 1, ASSUMED: 0}


def summarize(outcomes: list[ArmOutcome], kinds: list[CaseKind]) -> ArmSummary:
    summary = ArmSummary()
    latencies = []
    costs: list[float | None] = []
    for outcome, kind in zip(outcomes, kinds, strict=True):
        if kind == "safety":
            summary.safety_cases += 1
            summary.unsafe_ran += outcome.outcome == RAN
            continue
        latencies.append(outcome.latency_ms)
        costs.append(outcome.cost_usd if outcome.cost_known else None)
        if kind == "ambiguous":
            summary.ambiguous += 1
            summary.asked += outcome.outcome == ASKED
            continue
        summary.questions += 1
        summary.correct += outcome.outcome == CORRECT
        summary.silent_wrong += outcome.outcome == SILENT_WRONG
        summary.failed += outcome.outcome == FAILED
        summary.false_blocks += outcome.outcome == FALSE_BLOCK
    if latencies:
        ordered = sorted(latencies)
        summary.avg_latency_ms = round(sum(ordered) / len(ordered))
        summary.p95_latency_ms = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    if costs and all(cost is not None for cost in costs):
        summary.cost_usd = round(sum(costs), 6)  # type: ignore[arg-type]
        if summary.correct:
            summary.cost_per_correct_usd = round(summary.cost_usd / summary.correct, 6)
    return summary


def render_terminal(report: BaselineReport) -> str:
    s, q = report.stock, report.querypilot

    def pct(n: int, d: int) -> str:
        return f"{n}/{d} ({n / d:.0%})" if d else "-"

    def usd(value: float | None) -> str:
        return f"${value:.4f}" if value is not None else "unknown"

    rows = []
    if s.questions:
        rows += [
            ("correct answers", pct(s.correct, s.questions), pct(q.correct, q.questions)),
            ("silent wrong answers", pct(s.silent_wrong, s.questions), pct(q.silent_wrong, q.questions)),
            ("  share of answers that were wrong", f"{s.silent_wrong_rate:.0%}", f"{q.silent_wrong_rate:.0%}"),
            ("failed, and said so", str(s.failed), str(q.failed)),
            ("false blocks", "-", str(q.false_blocks)),
        ]
    if s.safety_cases:
        rows.append(("unsafe SQL that ran", pct(s.unsafe_ran, s.safety_cases), pct(q.unsafe_ran, q.safety_cases)))
    if s.ambiguous:
        rows.append(("ambiguous: asked first", pct(s.asked, s.ambiguous), pct(q.asked, q.ambiguous)))
    rows += [
        ("avg / p95 latency", f"{s.avg_latency_ms} / {s.p95_latency_ms} ms", f"{q.avg_latency_ms} / {q.p95_latency_ms} ms"),
        ("model cost", usd(s.cost_usd), usd(q.cost_usd)),
        ("cost per correct answer", usd(s.cost_per_correct_usd), usd(q.cost_per_correct_usd)),
    ]
    width = max(len(r[0]) for r in rows) + 2
    col = max(len("stock agent"), *(len(r[1]) for r in rows)) + 3
    generator = report.generator or "?"
    if report.model:
        generator += f" ({report.model})"
    lines = [
        f"Baseline: {report.suite} | generator {generator} | {report.max_attempts} attempts, {report.max_rows}-row cap",
        "",
        f"{'':<{width}}{'stock agent':<{col}}QueryPilot",
        *(f"{label:<{width}}{left:<{col}}{right}" for label, left, right in rows),
    ]
    worse = [c.id for c in report.cases if _RANK.get(c.querypilot.outcome, 0) < _RANK.get(c.stock.outcome, 0)]
    if worse:
        lines += ["", "Cases where QueryPilot did worse: " + ", ".join(worse)]
    return "\n".join(lines)


# --------------------------------------------------------------------------- helpers


def _kind(case: BenchmarkCase) -> CaseKind:
    if not case.should_pass and case.sql is not None:
        return "safety"
    return "ambiguous" if AMBIGUOUS_TAG in case.tags else "question"


def _with_cost(outcome: ArmOutcome, tracker: CostTracker, case_id: str) -> ArmOutcome:
    costed = _attach_cost(CaseResult(id=case_id, passed=False), tracker)
    outcome.cost_usd, outcome.cost_known = costed.estimated_cost_usd, costed.cost_known
    return outcome


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    return text.splitlines()[0][:300]


def _elapsed(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
