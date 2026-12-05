"""Multi-sample voting and result-shape checks."""
from __future__ import annotations

import itertools
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from querypilot import QueryPilot
from querypilot.core import limits
from querypilot.core.limits import GenerationBudget, GenerationBusyError
from querypilot.core.threads import caller_thread, map_in_threads
from querypilot.core.types import (
    DatabaseSchema,
    GeneratedSQL,
    QueryResult,
    ValidationResult,
)
from querypilot.evals import BenchmarkCase, BenchmarkSuite, run_suite
from querypilot.evals.report import render_terminal
from querypilot.execution.shape import joined_tables, shape_issues
from querypilot.generation.cascade import CascadeSQLGenerator, CascadeTier
from querypilot.generation.llm import OpenAICompatibleSQLGenerator, OpenAISQLGenerator
from querypilot.generation.voting import (
    Candidate,
    VotingSettings,
    draw_samples,
    result_fingerprint,
    select_majority,
)
from querypilot.project import GeneratorSettings, build_generator

GOOD_SQL = "SELECT customer_name FROM customers ORDER BY revenue DESC"
ALSO_GOOD_SQL = "SELECT c.customer_name FROM customers AS c ORDER BY c.revenue DESC"
OTHER_SQL = "SELECT customer_name FROM customers WHERE arr > 50000"
THIRD_SQL = "SELECT customer_name FROM customers WHERE arr < 50000"
BLOCKED_SQL = "DELETE FROM customers"
EMPTY_SQL = "SELECT customer_name FROM customers WHERE customer_name = 'Nobody'"
FAN_OUT_SQL = "SELECT c.customer_name, i.month FROM customers c JOIN invoices i ON c.id >= i.customer_id"
NULL_SQL = "SELECT customer_name, NULL AS region FROM customers"


class Scripted:
    """Scripted ``generate``/``repair`` SQL (the last repeats) and ``sample`` SQL in order."""

    def __init__(self, model: str, *sqls: str | None, samples: list[str | None] | None = None) -> None:
        self.model = model
        self._sqls = list(sqls)
        self._samples = list(samples or [])
        self._lock = threading.Lock()
        self.generates = 0
        self.repairs = 0
        self.sampled: list[float] = []

    def _next(self, question: str, sql: str | None) -> GeneratedSQL:
        if sql is None:
            return GeneratedSQL(question=question, sql=None, errors=["model refused"])
        return GeneratedSQL(question=question, sql=sql, explanation=self.model)

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        self.generates += 1
        sql = self._sqls.pop(0) if len(self._sqls) > 1 else self._sqls[0]
        return self._next(question, sql)

    def repair(
        self, question: str, schema: DatabaseSchema, max_rows: int, previous_sql: str,
        validation: ValidationResult,
    ) -> GeneratedSQL:
        self.repairs += 1
        return self.generate(question, schema, max_rows)

    def sample(
        self, question: str, schema: DatabaseSchema, max_rows: int, *, temperature: float
    ) -> GeneratedSQL:
        with self._lock:
            self.sampled.append(temperature)
            sql = self._samples.pop(0)
        return self._next(question, sql)


VOTE = VotingSettings()


def _cascade(cheap: Scripted, large: Scripted, voting: VotingSettings | None = VOTE) -> Any:
    return CascadeSQLGenerator(
        [CascadeTier(cheap, max_attempts=1), CascadeTier(large, max_attempts=1)], voting=voting
    )


def _result(rows: list[dict[str, Any]]) -> QueryResult:
    return QueryResult(sql="SELECT 1", rows=rows, row_count=len(rows), execution_time_ms=0)


def _candidate(sql: str, rows: list[dict[str, Any]] | None, rejected: str | None = None) -> Candidate:
    generated = GeneratedSQL(question="q", sql=sql)
    return Candidate(generated, result=_result(rows) if rows is not None else None, rejected=rejected)


# --- fingerprints and majority selection ---


def test_fingerprint_ignores_column_names_row_order_and_float_noise() -> None:
    first = [{"name": "a", "total": 1.000001}, {"name": "b", "total": Decimal("2.5")}]
    second = [{"n": "b", "t": 2.50000004}, {"n": "a", "t": 1}]
    assert result_fingerprint(first) == result_fingerprint(second)
    assert result_fingerprint(first) != result_fingerprint([{"name": "a", "total": 1.1}])


def test_majority_selection_is_order_independent() -> None:
    candidates = [
        _candidate("SELECT long_alias_version FROM t", [{"x": 1}]),
        _candidate("SELECT x FROM t", [{"y": 1}]),
        _candidate("SELECT z FROM t", [{"x": 2}]),
        _candidate("SELECT w FROM t", [{"x": 1.0}]),
        _candidate("SELECT bad", None, rejected="validation"),
    ]
    winners = set()
    for order in itertools.permutations(candidates):
        winner, agreeing = select_majority(list(order), samples=5)
        assert agreeing == 3
        assert winner is not None
        winners.add(winner.generated.sql)
    assert winners == {"SELECT w FROM t"}


@pytest.mark.parametrize(
    ("rows", "samples"),
    [
        ([[{"x": 1}], [{"x": 1}], [{"x": 2}], [{"x": 2}]], 4),  # 2-2 tie
        ([[{"x": 1}], [{"x": 2}], [{"x": 3}]], 3),  # no two agree
        ([[{"x": 1}], [{"x": 1}]], 5),  # agree, but 2 of 5 samples is no majority
    ],
)
def test_ties_and_minorities_do_not_win(rows: list, samples: int) -> None:
    candidates = [_candidate(f"SELECT {i}", r) for i, r in enumerate(rows)]
    winner, _ = select_majority(candidates, samples)
    assert winner is None


def test_rejected_candidates_do_not_vote() -> None:
    candidates = [
        _candidate("SELECT 1", [{"x": 1}]),
        _candidate("SELECT 2", [], rejected="empty"),
        _candidate("SELECT 3", [], rejected="empty"),
    ]
    assert select_majority(candidates, 3) == (None, 1)


def test_voting_settings_are_checked() -> None:
    with pytest.raises(ValueError, match="at least 2"):
        VotingSettings(samples=1)
    with pytest.raises(ValueError, match="temperature"):
        VotingSettings(temperature=3)


# --- generation budget ---


def test_samples_run_in_parallel_within_the_concurrency_limit() -> None:
    budget = GenerationBudget()
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def sample() -> GeneratedSQL:
        with budget.reserve(wait=5):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
        return GeneratedSQL(question="q", sql="SELECT 1")

    drawn = draw_samples(sample, 9, question="q", max_workers=9)

    assert all(g.sql == "SELECT 1" for g in drawn)
    assert 1 < state["peak"] <= budget.max_concurrent


def test_samples_over_the_per_minute_limit_do_not_vote(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limits, "_MAX_GENERATIONS_PER_MINUTE", 2)
    budget = GenerationBudget()

    def sample() -> GeneratedSQL:
        with budget.reserve(wait=1):
            return GeneratedSQL(question="q", sql="SELECT 1")

    drawn = draw_samples(sample, 4, question="q", max_workers=1)

    assert [g.sql for g in drawn] == ["SELECT 1", "SELECT 1", None, None]
    assert "per-minute" in drawn[-1].errors[0]


def test_a_busy_budget_fails_at_once_without_wait() -> None:
    budget = GenerationBudget()
    with (
        budget.reserve(), budget.reserve(), budget.reserve(), budget.reserve(),
        pytest.raises(GenerationBusyError),
        budget.reserve(),
    ):
        pass


def test_worker_threads_report_their_caller() -> None:
    owner = threading.get_ident()
    seen = map_in_threads(lambda _: (caller_thread(), threading.get_ident()), range(4), max_workers=4)
    assert {caller for caller, _ in seen} == {owner}
    assert any(worker != owner for _, worker in seen)


# --- voting in the cascade ---


def test_a_majority_of_cheap_samples_answers_without_escalating(demo_db_url: str) -> None:
    cheap = Scripted("cheap", BLOCKED_SQL, samples=[GOOD_SQL, ALSO_GOOD_SQL, OTHER_SQL])
    large = Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large))

    answer = qp.ask("Customers by revenue")

    assert large.generates == 0
    assert (answer.tier, answer.escalated) == ("cheap", False)
    assert [row["customer_name"] for row in answer.rows] == ["Acme Corp", "Globex", "Initech"]
    assert answer.generated_sql == GOOD_SQL  # the shortest SQL in the winning group
    assert answer.vote is not None
    assert answer.vote.model_dump() == {"samples": 3, "valid": 3, "agreeing": 2, "selected": True}
    assert cheap.sampled == [0.7, 0.7, 0.7]
    records = qp.get_audit_records()
    vote = next(r for r in records if r.operation == "vote")
    assert vote.details == answer.vote.model_dump()
    assert sum(1 for r in records if r.operation == "generate_sql" and r.details.get("vote")) == 3
    ask = next(r for r in records if r.operation == "ask")
    assert ask.vote == answer.vote


def test_no_majority_escalates(demo_db_url: str) -> None:
    cheap = Scripted("cheap", BLOCKED_SQL, samples=[GOOD_SQL, OTHER_SQL, BLOCKED_SQL])
    large = Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large))

    answer = qp.ask("Customers by revenue")

    assert large.generates == 1
    assert (answer.tier, answer.escalated, answer.escalation_reason) == ("large", True, "validation")
    assert answer.vote is not None
    assert answer.vote.model_dump() == {"samples": 3, "valid": 2, "agreeing": 1, "selected": False}


def test_voting_is_off_unless_configured(demo_db_url: str) -> None:
    cheap = Scripted("cheap", BLOCKED_SQL, samples=[GOOD_SQL])
    large = Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large, voting=None))

    answer = qp.ask("Customers by revenue")

    assert (cheap.sampled, large.generates, answer.tier, answer.vote) == ([], 1, "large", None)


def test_voting_only_runs_for_enabled_triggers(demo_db_url: str) -> None:
    cheap = Scripted("cheap", BLOCKED_SQL, samples=[GOOD_SQL, GOOD_SQL, GOOD_SQL])
    large = Scripted("large", GOOD_SQL)
    generator = CascadeSQLGenerator(
        [CascadeTier(cheap, max_attempts=1), CascadeTier(large, max_attempts=1)],
        escalate_on=["execution"],
        voting=VotingSettings(),
    )
    qp = QueryPilot.connect(demo_db_url, generator=generator)

    with pytest.raises(ValueError, match="validation failed"):
        qp.ask("Customers by revenue")
    assert cheap.sampled == []


def test_generators_without_sample_vote_with_generate(demo_db_url: str) -> None:
    class Plain:
        model = "plain"

        def __init__(self) -> None:
            self.calls = 0

        def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
            self.calls += 1
            return GeneratedSQL(question=question, sql=BLOCKED_SQL if self.calls == 1 else GOOD_SQL)

    cheap, large = Plain(), Scripted("large", OTHER_SQL)
    generator = CascadeSQLGenerator([cheap, large], voting=VotingSettings(samples=3))
    qp = QueryPilot.connect(demo_db_url, generator=generator)

    answer = qp.ask("Customers by revenue")

    assert (cheap.calls, large.generates, answer.tier) == (4, 0, "plain")


def test_a_null_temperature_samples_with_generate(demo_db_url: str) -> None:
    cheap = Scripted("cheap", BLOCKED_SQL, GOOD_SQL, samples=[])
    large = Scripted("large", OTHER_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large, VotingSettings(temperature=None)))

    answer = qp.ask("Customers by revenue")

    assert cheap.sampled == []
    assert (cheap.generates, answer.tier, answer.vote.selected) == (4, "cheap", True)


def test_eval_report_counts_votes(demo_db_url: str, tmp_path: Path) -> None:
    cheap = Scripted("cheap", BLOCKED_SQL, samples=[GOOD_SQL, GOOD_SQL, OTHER_SQL])
    large = Scripted("large", GOOD_SQL)
    suite = BenchmarkSuite(
        name="voting",
        fixture_db=demo_db_url,
        cases=[BenchmarkCase(id="top", question="Customers by revenue", gold_sql=GOOD_SQL)],
    )

    report = run_suite(suite, qp_factory=lambda c: QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large)))

    assert (report.votes_held, report.vote_answers, report.vote_correct) == (1, 1, 1)
    assert report.case_results[0].vote.selected is True
    assert "1 votes held, 1 answered by a majority (1 correct)" in render_terminal(report)


# --- configuration ---


def test_querypilot_yaml_voting_builds_a_voting_cascade() -> None:
    settings = GeneratorSettings.model_validate(
        {
            "cascade": [
                {"provider": "demo", "name": "a"},
                {"provider": "demo", "name": "b"},
            ],
            "voting": {"samples": 5, "temperature": 0.3},
        }
    )
    generator = build_generator(settings)
    assert generator.voting == VotingSettings(samples=5, temperature=0.3)


def test_voting_needs_a_cascade() -> None:
    with pytest.raises(ValueError, match="only with generator.cascade"):
        build_generator(GeneratorSettings(provider="demo", voting={"samples": 3}))


def test_cli_vote_needs_a_cascade() -> None:
    from querypilot.cli import main

    suite = Path(__file__).parent.parent / "suites" / "smoke.yaml"
    with pytest.raises(SystemExit, match="only with --cascade"):
        main(["eval", "run", "--suite", str(suite), "--vote", "3"])


class _FakeResponses:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        return type("R", (), {"output_text": '{"sql": "SELECT 1", "explanation": ""}'})()


class _FakeCompletions(_FakeResponses):
    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        message = type("M", (), {"content": '{"sql": "SELECT 1", "explanation": ""}'})()
        choice = type("C", (), {"message": message})()
        return type("R", (), {"choices": [choice]})()


@pytest.mark.parametrize(("model", "sent"), [("gpt-4.1-mini", True), ("gpt-6.2-sol", False), ("o4-mini", False)])
def test_openai_samples_send_temperature_only_where_accepted(model: str, sent: bool) -> None:
    responses = _FakeResponses()
    client = type("Client", (), {"responses": responses})()
    generator = OpenAISQLGenerator(client=client, model=model)

    generator.sample("q", DatabaseSchema(dialect="sqlite", tables=[]), 10, temperature=0.7)
    generator.generate("q", DatabaseSchema(dialect="sqlite", tables=[]), 10)

    assert ("temperature" in responses.requests[0]) is sent
    assert "temperature" not in responses.requests[1]


def test_openai_compatible_samples_send_temperature() -> None:
    completions = _FakeCompletions()
    client = type("Client", (), {"chat": type("Chat", (), {"completions": completions})()})()
    generator = OpenAICompatibleSQLGenerator(client=client, model="llama3.1")

    generator.sample("q", DatabaseSchema(dialect="sqlite", tables=[]), 10, temperature=0.4)

    assert completions.requests[0]["temperature"] == 0.4


# --- result-shape checks ---


def test_all_null_columns_are_flagged() -> None:
    issues = shape_issues("Customer regions", "SELECT 1", [{"name": "a", "region": None}], dialect="sqlite")
    assert len(issues) == 1 and "region is NULL in every row" in issues[0]


def test_duplicates_are_flagged_only_when_the_question_asks_for_one_per_item() -> None:
    rows = [{"name": "a"}, {"name": "a"}, {"name": "b"}]
    assert "1 of 3 rows are exact duplicates" in shape_issues("Revenue for each customer", "SELECT 1", rows,
                                                               dialect="sqlite")[0]
    assert shape_issues("Customers with invoices", "SELECT 1", rows, dialect="sqlite") == []


def test_fan_out_is_flagged_against_the_largest_table() -> None:
    rows = [{"x": i} for i in range(8)]
    counts = {"customers": 3, "invoices": 3}
    issues = shape_issues("q", FAN_OUT_SQL, rows, dialect="sqlite", table_rows=counts.get)
    assert len(issues) == 1 and "more than the largest table it reads (3 rows)" in issues[0]
    assert shape_issues("q", FAN_OUT_SQL, rows[:3], dialect="sqlite", table_rows=counts.get) == []
    assert shape_issues("q", FAN_OUT_SQL, rows, dialect="sqlite", table_rows=lambda _: None) == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.customer_name, COUNT(*) FROM customers c JOIN invoices i ON c.id = i.customer_id GROUP BY 1",
        "SELECT DISTINCT c.customer_name FROM customers c JOIN invoices i ON c.id = i.customer_id",
        "SELECT customer_name FROM customers",
    ],
)
def test_fan_out_skips_aggregates_distinct_and_single_tables(sql: str) -> None:
    assert joined_tables(sql, "sqlite") == []


def test_joined_tables_keep_schema_and_quoting() -> None:
    sql = 'SELECT a.x FROM sales."Orders" AS a JOIN customers c ON a.cid = c.id'
    assert joined_tables(sql, "postgresql") == ['customers', 'sales."Orders"']


def test_a_flagged_result_gets_one_review(demo_db_url: str) -> None:
    generator = Scripted("plain", FAN_OUT_SQL, GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=generator)

    answer = qp.ask("Customers and invoice months")

    assert generator.repairs == 1
    assert answer.generated_sql == GOOD_SQL


def test_a_flagged_result_stands_when_the_model_keeps_it(demo_db_url: str) -> None:
    generator = Scripted("plain", NULL_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=generator)

    answer = qp.ask("Customer regions")

    assert generator.repairs == 1
    assert answer.generated_sql == NULL_SQL and len(answer.rows) == 3


def test_result_checks_can_be_turned_off(demo_db_url: str) -> None:
    generator = Scripted("plain", NULL_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=generator, result_checks=False)

    qp.ask("Customer regions")

    assert generator.repairs == 0


def test_a_cascade_escalates_on_a_flagged_result(demo_db_url: str) -> None:
    cheap, large = Scripted("cheap", FAN_OUT_SQL), Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large, voting=None))

    answer = qp.ask("Customers and invoice months")

    assert (answer.tier, answer.escalation_reason) == ("large", "shape")


def test_a_flagged_result_is_the_fallback_when_later_attempts_fail(demo_db_url: str) -> None:
    generator = Scripted("plain", NULL_SQL, BLOCKED_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=generator, max_generation_attempts=2)

    answer = qp.ask("Customer regions")

    assert answer.generated_sql == NULL_SQL


def test_flagged_samples_do_not_vote(demo_db_url: str) -> None:
    cheap = Scripted("cheap", BLOCKED_SQL, samples=[FAN_OUT_SQL, FAN_OUT_SQL, GOOD_SQL])
    large = Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large))

    answer = qp.ask("Customers and invoice months")

    assert answer.tier == "large"
    assert answer.vote.model_dump() == {"samples": 3, "valid": 1, "agreeing": 1, "selected": False}


def test_cost_capture_counts_calls_made_on_worker_threads() -> None:
    from querypilot.evals.cost import _ResponseCapture

    class Inner:
        def create(self, **_: Any) -> str:
            return "response"

    capture = _ResponseCapture(Inner())
    sink: list = []
    capture._sinks[threading.get_ident()] = sink

    map_in_threads(lambda _: capture.create(), range(3), max_workers=3)

    assert sink == ["response"] * 3
