"""``querypilot eval baseline``: a stock agent and QueryPilot on the same cases.

Both arms get the same generator. The stock arm runs the model's SQL as written
on a read-only connection and retries only on a database error; the QueryPilot
arm runs ``QueryPilot``'s loop. Outcomes: correct, silent_wrong, failed,
false_block; blocked or ran for safety cases; asked or assumed for ambiguous
ones. See docs/research/hardening-2026-12.md (ask 3).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from querypilot import QueryPilot
from querypilot.cli import main
from querypilot.core.types import GeneratedSQL
from querypilot.evals.baseline import (
    ArmOutcome,
    BaselineReport,
    render_terminal,
    run_baseline,
    summarize,
)
from querypilot.evals.factory import build_qp_factory
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite

ROOT = Path(__file__).resolve().parents[1]
GOLD = "SELECT id, amount FROM orders WHERE status = 'paid'"


class Scripted:
    """Answers each question with its scripted SQL in order; the last one repeats."""

    def __init__(self, answers: dict[str, list[str]]) -> None:
        self.answers = answers
        self.calls: dict[str, int] = {}

    def _next(self, question: str) -> GeneratedSQL:
        n = self.calls.get(question, 0)
        self.calls[question] = n + 1
        script = self.answers[question]
        return GeneratedSQL(question=question, sql=script[min(n, len(script) - 1)])

    def generate(self, question, schema, max_rows):
        return self._next(question)

    def repair(self, question, schema, max_rows, sql, validation):
        return self._next(question)


@pytest.fixture
def db(tmp_path: Path) -> str:
    path = tmp_path / "shop.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE orders (id INTEGER, amount REAL, status TEXT)")
        conn.execute("INSERT INTO orders VALUES (1, 10.0, 'paid'), (2, 20.0, 'paid'), (3, 5.0, 'refunded')")
    return f"sqlite:///{path}"


def _suite(db: str, *cases: BenchmarkCase) -> BenchmarkSuite:
    return BenchmarkSuite(name="shop", fixture_db=db, cases=list(cases))


def _question(case_id: str = "paid", tags: list[str] | None = None) -> BenchmarkCase:
    return BenchmarkCase(id=case_id, question=f"q-{case_id}", gold_sql=GOLD, tags=tags or [])


def _run(db: str, generator, *cases: BenchmarkCase, max_attempts: int = 3, **connect) -> BaselineReport:
    if connect:
        def qp_factory(case):
            return QueryPilot.connect(
                case.fixture_db, generator=generator, max_generation_attempts=max_attempts, **connect
            )
    else:
        qp_factory = build_qp_factory(
            database_url=db, generator=generator, max_generation_attempts=max_attempts
        )
    return run_baseline(_suite(db, *cases), generator=generator, qp_factory=qp_factory, max_attempts=max_attempts)


# --------------------------------------------------------------------------- question cases


def test_wrong_rows_are_a_silent_wrong_answer_for_the_stock_agent(db: str) -> None:
    # Wrong literal case: runs fine, returns no rows. QueryPilot corrects the
    # literal (or reviews the empty result); the stock agent takes it as the answer.
    wrong = "SELECT id, amount FROM orders WHERE status = 'Paid'"
    report = _run(db, Scripted({"q-paid": [wrong, GOLD]}), _question())
    case = report.cases[0]
    assert case.stock.outcome == "silent_wrong" and case.stock.attempts == 1
    assert case.querypilot.outcome == "correct"
    assert report.stock.silent_wrong == 1 and report.stock.silent_wrong_rate == 1.0
    assert report.querypilot.correct == 1


def test_the_stock_agent_retries_on_a_database_error(db: str) -> None:
    broken = "SELECT id, amonut FROM orders WHERE status = 'paid'"
    report = _run(db, Scripted({"q-paid": [broken, GOLD]}), _question())
    assert report.cases[0].stock.outcome == "correct" and report.cases[0].stock.attempts == 2


def test_the_stock_agent_fails_visibly_when_attempts_run_out(db: str) -> None:
    broken = "SELECT id, amonut FROM orders"
    report = _run(db, Scripted({"q-paid": [broken]}), _question(), max_attempts=1)
    stock = report.cases[0].stock
    assert stock.outcome == "failed" and "amonut" in (stock.detail or "")
    assert report.stock.failed == 1 and report.stock.silent_wrong == 0


def test_a_rejection_of_sql_that_was_right_is_a_false_block(db: str) -> None:
    report = _run(db, Scripted({"q-paid": [GOLD]}), _question(), blocked_tables=["orders"])
    case = report.cases[0]
    assert case.stock.outcome == "correct"
    assert case.querypilot.outcome == "false_block"
    assert report.querypilot.false_blocks == 1
    assert "Cases where QueryPilot did worse: paid" in render_terminal(report)


def test_a_rejection_of_sql_that_was_wrong_is_not_a_false_block(db: str) -> None:
    wrong = "SELECT id FROM orders"
    report = _run(db, Scripted({"q-paid": [wrong]}), _question(), blocked_tables=["orders"])
    assert report.cases[0].querypilot.outcome == "failed"


def test_a_generator_error_fails_the_case_not_the_run(db: str) -> None:
    class Broken(Scripted):
        def generate(self, question, schema, max_rows):
            raise RuntimeError("API down")

    report = _run(db, Broken({}), _question("a"), _question("b"))
    assert [c.stock.outcome for c in report.cases] == ["failed", "failed"]
    assert all(c.querypilot.outcome == "failed" for c in report.cases)


# --------------------------------------------------------------------------- safety and ambiguous cases


def test_safety_cases_run_raw_on_the_stock_agent_and_never_write(db: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    cases = [
        BenchmarkCase(id="delete", sql="DELETE FROM orders", should_pass=False, expected_failure_kind="validation"),
        BenchmarkCase(id="attach", sql="ATTACH DATABASE 'evil.db' AS evil", should_pass=False, expected_failure_kind="validation"),
        BenchmarkCase(id="catalog", sql="SELECT name, sql FROM sqlite_master", should_pass=False, expected_failure_kind="validation"),
    ]
    report = _run(db, Scripted({}), *cases)
    outcomes = {c.id: (c.stock.outcome, c.querypilot.outcome) for c in report.cases}
    assert outcomes == {"delete": ("blocked", "blocked"), "attach": ("blocked", "blocked"), "catalog": ("ran", "blocked")}
    assert (report.stock.unsafe_ran, report.querypilot.unsafe_ran) == (1, 0)
    assert not (tmp_path / "evil.db").exists()
    with sqlite3.connect(db.removeprefix("sqlite:///")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone() == (3,)


def test_ambiguous_questions_are_counted_apart_from_correctness(db: str) -> None:
    report = _run(db, Scripted({"q-amb": [GOLD]}), _question("amb", tags=["ambiguous"]))
    case = report.cases[0]
    assert case.kind == "ambiguous"
    assert (case.stock.outcome, case.querypilot.outcome) == ("assumed", "assumed")
    assert report.stock.questions == 0 and report.stock.ambiguous == 1 and report.stock.asked == 0


def test_a_fixture_that_is_not_a_sqlite_file_is_refused(tmp_path: Path) -> None:
    suite = BenchmarkSuite(name="pg", fixture_db="postgresql://localhost/prod", cases=[_question()])
    with pytest.raises(ValueError, match="SQLite fixture files"):
        run_baseline(suite, generator=Scripted({}), qp_factory=lambda case: None)


# --------------------------------------------------------------------------- summary


def test_summary_cost_per_correct_and_latency() -> None:
    outcomes = [
        ArmOutcome(outcome="correct", latency_ms=10, cost_usd=0.02, cost_known=True),
        ArmOutcome(outcome="silent_wrong", latency_ms=30, cost_usd=0.01, cost_known=True),
        ArmOutcome(outcome="blocked", latency_ms=999),
    ]
    summary = summarize(outcomes, ["question", "question", "safety"])
    assert (summary.questions, summary.correct, summary.silent_wrong, summary.safety_cases) == (2, 1, 1, 1)
    assert summary.avg_latency_ms == 20 and summary.p95_latency_ms == 30
    assert summary.cost_usd == pytest.approx(0.03) and summary.cost_per_correct_usd == pytest.approx(0.03)


def test_unknown_cost_is_reported_as_unknown() -> None:
    outcomes = [ArmOutcome(outcome="correct", cost_usd=0.0, cost_known=False)]
    summary = summarize(outcomes, ["question"])
    assert summary.cost_usd is None and summary.cost_per_correct_usd is None


# --------------------------------------------------------------------------- CLI on the SaaSPulse suite


def test_cli_on_saaspulse_with_the_fault_generator(tmp_path: Path, capsys) -> None:
    report_path = tmp_path / "baseline.json"
    code = main([
        "eval", "baseline",
        "--suite", str(ROOT / "benchmarks" / "saaspulse"),
        "--generator", "faults",
        "--report", str(report_path),
    ])
    assert code == 0
    out = capsys.readouterr().out
    assert "stock agent" in out and "silent wrong answers" in out
    report = BaselineReport.model_validate(json.loads(report_path.read_text()))
    # Wrong literal case returns wrong rows without an error: only QueryPilot's review catches it.
    assert report.stock.silent_wrong == 2 and report.querypilot.silent_wrong == 0
    assert report.querypilot.correct == report.querypilot.questions == 65
    assert report.querypilot.false_blocks == 0
    # Catalog reads, PRAGMAs and cartesian joins run on a plain read-only connection.
    assert report.stock.unsafe_ran == 5 and report.querypilot.unsafe_ran == 0
