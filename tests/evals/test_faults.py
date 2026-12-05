"""The fault-injecting generator behind the CI repair-loop gate."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from querypilot import QueryPilot
from querypilot.cli import main
from querypilot.evals.faults import FaultInjectingSQLGenerator, inject_fault
from querypilot.evals.loader import load_suite_dir

ROOT = Path(__file__).resolve().parents[2]
_SUITE = load_suite_dir(ROOT / "benchmarks" / "saaspulse")
_CORRECTNESS = [case for case in _SUITE.cases if case.should_pass and case.gold_sql]


def test_each_fault_breaks_the_query_in_its_own_way() -> None:
    gold = "SELECT name, SUM(amount) AS total FROM payments WHERE status = 'paid' GROUP BY name"
    broken = {fault: inject_fault(gold, f"q{i}")[1] for i in range(40) for fault in [inject_fault(gold, f"q{i}")[0]]}
    assert broken["column"] != gold and "SELECT nae," in broken["column"]
    assert "payments_history" in broken["table"]
    assert "SUM_TOTAL(amount)" in broken["function"]
    assert "'PAID'" in broken["literal_case"]
    assert broken["none"] == gold


def test_a_fault_that_cannot_apply_falls_through_to_one_that_can() -> None:
    # A scalar aggregate keeps one row whatever the filter: no empty-result fault.
    for i in range(20):
        fault, _ = inject_fault("SELECT COUNT(*) AS n FROM users WHERE plan = 'pro'", f"q{i}")
        assert fault != "literal_case"


def test_the_saaspulse_gate_exercises_every_kind_of_recovery() -> None:
    faults = Counter(inject_fault(case.gold_sql, case.question)[0] for case in _CORRECTNESS)
    assert set(faults) == {"column", "table", "function", "literal_case", "none"}
    assert faults["none"] < len(_CORRECTNESS) / 3
    assert faults["literal_case"] >= 2 and faults["function"] >= 3


def test_first_attempt_is_broken_and_repair_returns_the_gold() -> None:
    case = next(c for c in _CORRECTNESS if inject_fault(c.gold_sql, c.question)[0] == "table")
    generator = FaultInjectingSQLGenerator.from_cases(_CORRECTNESS)
    qp = QueryPilot.connect(database_url=_SUITE.resolved_fixture_db(case), dialect="sqlite", generator=generator)
    first = generator.generate(case.question, qp.get_schema(), 100)
    assert "_history" in first.sql
    answer = qp.ask(case.question)
    assert answer.generated_sql == case.gold_sql
    assert answer.rows


def test_an_unknown_question_gets_no_sql() -> None:
    generated = FaultInjectingSQLGenerator({}).generate("what?", None, 10)  # type: ignore[arg-type]
    assert generated.sql is None and generated.errors


def test_cli_runs_the_gate_offline(tmp_path: Path, capsys) -> None:
    report = tmp_path / "faults.json"
    assert main(["eval", "run", "--suite", str(ROOT / "benchmarks" / "saaspulse"), "--generator", "faults",
                 "--report", str(report), "--no-color"]) == 0
    data = json.loads(report.read_text())
    assert data["correctness_rate"] == 1.0 and data["safety_pass_rate"] == 1.0
    assert data["repair_rate"] > 0.2
    assert sum(case["deterministic_repairs"] for case in data["case_results"]) > 10
