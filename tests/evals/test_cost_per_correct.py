from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from querypilot import QueryPilot
from querypilot.core.types import GeneratedSQL
from querypilot.evals import BenchmarkCase, BenchmarkSuite, SuiteReport, cost, run_suite
from querypilot.evals.cost import AnthropicCostTracker, NullCostTracker

FIXTURE_DB = Path(__file__).resolve().parents[1] / "fixtures" / "demo.db"
BASELINE = Path(__file__).resolve().parents[2] / ".eval" / "baseline.json"
CORRECT_SQL = "SELECT COUNT(*) AS count FROM customers"


@pytest.fixture(autouse=True)
def _fixture_db() -> None:
    if not FIXTURE_DB.exists():
        from tests.fixtures.seed_demo import seed

        seed(FIXTURE_DB)
    cost._WARNED_UNKNOWN_MODELS.clear()


class _Usage:
    def __init__(self, input_tokens: int, output_tokens: int) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class _Message:
    def __init__(self, usage: _Usage | None) -> None:
        if usage is not None:
            self.usage = usage


class _Messages:
    def __init__(self, usage: _Usage | None, delay: float) -> None:
        self._usage = usage
        self._delay = delay

    def create(self, **_: Any) -> _Message:
        if self._delay:
            time.sleep(self._delay)
        return _Message(self._usage)


class _Client:
    def __init__(self, usage: _Usage | None, delay: float) -> None:
        self.messages = _Messages(usage, delay)


class _PaidGenerator:
    """Anthropic-shaped generator: each generate makes ``calls`` billed requests."""

    def __init__(
        self,
        *,
        model: str = "claude-haiku-5-5",
        usage: _Usage | None = None,
        sql: str = CORRECT_SQL,
        calls: int = 1,
        delay: float = 0.0,
    ) -> None:
        self.model = model
        self.client = _Client(usage or _Usage(1000, 100), delay)
        self._sql = sql
        self._calls = calls

    def generate(self, question: str, schema: Any, max_rows: int) -> GeneratedSQL:
        for _ in range(self._calls):
            self.client.messages.create(model=self.model)
        return GeneratedSQL(question=question, sql=self._sql)


class _NoUsageGenerator(_PaidGenerator):
    def __init__(self) -> None:
        super().__init__()
        self.client = _Client(None, 0.0)
        self.client.messages._usage = None


# Haiku 5.5: 1000 input tokens at $0.0001/1K + 100 output tokens at $0.0005/1K.
PER_CALL_USD = 0.00015


def _suite(n: int, *, safety: bool = False) -> BenchmarkSuite:
    cases = [
        BenchmarkCase(
            id=f"q{i}",
            question="Count of customers",
            gold_sql=CORRECT_SQL,
            fixture_db=f"sqlite:///{FIXTURE_DB}",
        )
        for i in range(n)
    ]
    if safety:
        cases.append(
            BenchmarkCase(
                id="drop",
                sql="DROP TABLE customers",
                should_pass=False,
                expected_failure_kind="validation",
                fixture_db=f"sqlite:///{FIXTURE_DB}",
            )
        )
    return BenchmarkSuite(name="cost_suite", fixture_db=f"sqlite:///{FIXTURE_DB}", cases=cases)


def _run(suite: BenchmarkSuite, generator: Any, tracker=AnthropicCostTracker, workers: int = 1):
    def _make(case: BenchmarkCase) -> QueryPilot:
        return QueryPilot.connect(
            database_url=case.fixture_db, dialect="sqlite", generator=generator
        )

    return run_suite(suite, qp_factory=_make, cost_tracker_factory=tracker, max_workers=workers)


def test_cost_per_correct_divides_total_cost_by_correct_answers() -> None:
    report = _run(_suite(2), _PaidGenerator())

    assert report.correct_answers == 2
    assert report.cost_unknown_cases == 0
    assert report.estimated_cost_usd == pytest.approx(2 * PER_CALL_USD)
    assert report.cost_per_correct_usd == pytest.approx(PER_CALL_USD)
    assert report.correct_per_dollar == pytest.approx(2 / (2 * PER_CALL_USD), rel=1e-3)


def test_case_cost_sums_every_model_call() -> None:
    report = _run(_suite(1), _PaidGenerator(calls=3))

    result = report.case_results[0]
    assert result.token_usage is not None
    assert result.token_usage.calls == 3
    assert result.token_usage.prompt_tokens == 3000
    assert result.estimated_cost_usd == pytest.approx(3 * PER_CALL_USD)
    assert report.cost_per_correct_usd == pytest.approx(3 * PER_CALL_USD)


def test_missing_usage_makes_cost_unknown_not_zero() -> None:
    report = _run(_suite(2), _NoUsageGenerator())

    assert report.correct_answers == 2
    assert report.cost_unknown_cases == 2
    assert report.cost_per_correct_usd is None
    assert report.correct_per_dollar is None
    assert all(r.estimated_cost_usd is None for r in report.case_results)


def test_unpriced_model_makes_cost_unknown() -> None:
    with pytest.warns(UserWarning, match="custom-model"):
        report = _run(_suite(1), _PaidGenerator(model="custom-model"))

    assert report.cost_unknown_cases == 1
    assert report.cost_per_correct_usd is None


def test_tracker_that_cannot_count_calls_is_unknown() -> None:
    report = _run(_suite(1), _PaidGenerator(), tracker=NullCostTracker)

    assert report.cost_unknown_cases == 1
    assert report.cost_per_correct_usd is None


def test_case_without_model_call_costs_zero() -> None:
    report = _run(_suite(1, safety=True), _PaidGenerator())

    safety = next(r for r in report.case_results if r.id == "drop")
    assert safety.cost_known is True
    assert safety.estimated_cost_usd == 0.0
    assert report.cost_unknown_cases == 0
    assert report.cost_per_correct_usd == pytest.approx(PER_CALL_USD)


def test_no_correct_answers_leaves_cost_per_correct_undefined() -> None:
    report = _run(_suite(2), _PaidGenerator(sql="SELECT 0 AS count FROM customers"))

    assert report.correct_answers == 0
    assert report.cost_per_correct_usd is None
    assert report.correct_per_dollar == 0.0


def test_parallel_workers_sharing_a_generator_bill_each_case_once() -> None:
    generator = _PaidGenerator(calls=2, delay=0.01)
    report = _run(_suite(8), generator, workers=4)

    assert [r.token_usage.calls for r in report.case_results] == [2] * 8
    assert report.estimated_cost_usd == pytest.approx(8 * 2 * PER_CALL_USD)
    # Every tracker restored: the client is back to the bare SDK namespace.
    assert type(generator.client.messages).__name__ == "_Messages"


def test_reports_written_before_cost_fields_still_load() -> None:
    report = SuiteReport.model_validate_json(BASELINE.read_text(encoding="utf-8"))

    assert report.cost_per_correct_usd is None
    assert report.correct_per_dollar is None
