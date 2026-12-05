from __future__ import annotations

import json
from pathlib import Path

import pytest

from querypilot.cli import main as cli_main
from querypilot.evals import matrix as matrix_module
from querypilot.evals.matrix import (
    GeneratorSpec,
    MatrixError,
    parse_generator_specs,
    run_matrix,
    write_matrix,
)
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite, SuiteThresholds

FIXTURE_DB = Path(__file__).resolve().parents[1] / "fixtures" / "demo.db"


@pytest.fixture(scope="module")
def fixture_db_url() -> str:
    if not FIXTURE_DB.exists():
        from tests.fixtures.seed_demo import seed

        seed(FIXTURE_DB)
    return f"sqlite:///{FIXTURE_DB}"


def _suite(url: str) -> BenchmarkSuite:
    return BenchmarkSuite(
        name="matrix_suite",
        fixture_db=url,
        thresholds=SuiteThresholds(correctness_rate=0.9),
        cases=[
            BenchmarkCase(
                id="count_customers",
                question="Count of customers",
                gold_sql="SELECT COUNT(*) AS count FROM customers",
            )
        ],
    )


def test_parse_specs_splits_on_first_colon_only() -> None:
    specs = parse_generator_specs(
        "anthropic:claude-haiku-5-5, anthropic:claude-sonnet-5-5,openai-compatible:llama3.1:8b,demo"
    )

    assert specs == [
        GeneratorSpec("anthropic", "claude-haiku-5-5"),
        GeneratorSpec("anthropic", "claude-sonnet-5-5"),
        GeneratorSpec("openai-compatible", "llama3.1:8b"),
        GeneratorSpec("demo", None),
    ]
    assert specs[2].label == "openai-compatible:llama3.1:8b"
    assert specs[2].slug == "openai-compatible__llama3.1__8b"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("bogus:model", "Unknown generator"),
        ("demo,demo", "Duplicate generators"),
        (" , ", "at least one"),
    ],
)
def test_parse_specs_rejects_bad_values(value: str, message: str) -> None:
    with pytest.raises(MatrixError, match=message):
        parse_generator_specs(value)


def test_run_matrix_offline_ranks_every_generator(fixture_db_url: str, tmp_path: Path) -> None:
    specs = parse_generator_specs("demo,demo:second")
    seen: list[str] = []

    result = run_matrix(
        _suite(fixture_db_url),
        specs,
        database_url=fixture_db_url,
        on_report=lambda spec, _: seen.append(spec.label),
    )
    out = write_matrix(result, specs, tmp_path / "board")

    assert seen == ["demo", "demo:second"]
    assert [e.label for e in result.leaderboard.entries] == ["demo", "demo:second"]
    assert result.leaderboard.min_correctness == 0.9
    # The demo generator has no usage, so cost per correct is unknown, not zero.
    assert all(r.cost_per_correct_usd is None for r in result.reports)
    assert sorted(p.name for p in out.iterdir()) == [
        "demo.json",
        "demo__second.json",
        "leaderboard.json",
        "leaderboard.md",
    ]


def test_run_matrix_builds_all_generators_before_running(
    fixture_db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _build(name: str, **_):
        if name == "anthropic":
            raise ValueError("missing ANTHROPIC_API_KEY")
        from querypilot.generation.sql_generator import DemoSQLGenerator

        return DemoSQLGenerator()

    def _never_run(*_, **__):
        raise AssertionError("a suite ran before every generator was built")

    monkeypatch.setattr(matrix_module, "build_generator", _build)
    monkeypatch.setattr(matrix_module, "run_suite", _never_run)

    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        run_matrix(
            _suite(fixture_db_url),
            parse_generator_specs("demo,anthropic:claude-sonnet-5-5"),
            database_url=fixture_db_url,
        )


def test_eval_matrix_cli_writes_reports_and_leaderboard(
    fixture_db_url: str, tmp_path: Path, capsys
) -> None:
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        f"""
name: cli_matrix
fixture_db: {fixture_db_url}
cases:
  - id: count_customers
    question: "Count of customers"
    gold_sql: "SELECT COUNT(*) AS count FROM customers"
""",
        encoding="utf-8",
    )
    out = tmp_path / "out"

    exit_code = cli_main(
        [
            "eval",
            "matrix",
            "--suite",
            str(suite),
            "--generators",
            "demo,demo:b",
            "--min-correctness",
            "0.5",
            "--output-dir",
            str(out),
            "--no-color",
        ]
    )

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert "demo: correctness 100.0%" in printed
    assert "QueryPilot Eval Leaderboard" in printed
    board = json.loads((out / "leaderboard.json").read_text(encoding="utf-8"))
    assert board["min_correctness"] == 0.5
    assert [e["label"] for e in board["entries"]] == ["demo", "demo:b"]
    report = json.loads((out / "demo__b.json").read_text(encoding="utf-8"))
    assert report["generator_name"] == "demo"
    assert report["cost_per_correct_usd"] is None


def test_eval_matrix_cli_rejects_unknown_generator(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="Unknown generator"):
        cli_main(["eval", "matrix", "--suite", "x.yaml", "--generators", "nope"])
