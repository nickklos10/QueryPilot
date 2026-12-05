"""Model cascade: escalation triggers, attempt budgets, reporting and cost by tier."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from querypilot import QueryPilot
from querypilot.core.types import DatabaseSchema, GeneratedSQL, ValidationResult
from querypilot.evals import BenchmarkCase, BenchmarkSuite, run_suite
from querypilot.evals.factory import cost_tracker_factory_for
from querypilot.evals.matrix import (
    CascadeSpec,
    GeneratorSpec,
    MatrixError,
    parse_generator_specs,
)
from querypilot.generation import llm
from querypilot.generation.cascade import CascadeSQLGenerator, CascadeTier
from querypilot.generation.llm import AnthropicSQLGenerator
from querypilot.project import GeneratorSettings, build_generator

GOOD_SQL = "SELECT customer_name FROM customers ORDER BY revenue DESC"
EMPTY_SQL = "SELECT customer_name FROM customers WHERE customer_name = 'Nobody'"
EMPTY_SQL_2 = "SELECT customer_name FROM customers WHERE customer_name = 'Nobody Else'"
BLOCKED_SQL = "DELETE FROM customers"
BROKEN_SQL = "SELECT nosuchfunc(customer_name) AS x FROM customers"


class Scripted:
    """Returns the scripted SQL in order (the last one repeats) and counts calls."""

    def __init__(self, model: str, *sqls: str | None) -> None:
        self.model = model
        self._sqls = list(sqls)
        self.generates = 0
        self.repairs = 0

    @property
    def calls(self) -> int:
        return self.generates + self.repairs

    def _next(self, question: str) -> GeneratedSQL:
        sql = self._sqls.pop(0) if len(self._sqls) > 1 else self._sqls[0]
        if sql is None:
            return GeneratedSQL(question=question, sql=None, errors=["model refused"])
        return GeneratedSQL(question=question, sql=sql, explanation=self.model)

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        self.generates += 1
        return self._next(question)

    def repair(
        self, question: str, schema: DatabaseSchema, max_rows: int, previous_sql: str,
        validation: ValidationResult,
    ) -> GeneratedSQL:
        self.repairs += 1
        return self._next(question)


def _cascade(cheap: Scripted, large: Scripted, **kwargs: Any) -> CascadeSQLGenerator:
    attempts = kwargs.pop("attempts", (2, 2))
    return CascadeSQLGenerator(
        [CascadeTier(cheap, max_attempts=attempts[0]), CascadeTier(large, max_attempts=attempts[1])],
        **kwargs,
    )


def test_large_tier_is_never_called_when_the_cheap_tier_succeeds(demo_db_url: str) -> None:
    cheap, large = Scripted("cheap", GOOD_SQL), Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large))

    answer = qp.ask("Top customers")

    assert (cheap.calls, large.calls) == (1, 0)
    assert (answer.tier, answer.escalated, answer.escalation_reason) == ("cheap", False, None)
    ask = next(r for r in qp.get_audit_records() if r.operation == "ask")
    assert (ask.tier, ask.escalated, ask.escalation_reason) == ("cheap", False, None)


@pytest.mark.parametrize(
    ("cheap_sqls", "reason", "cheap_calls"),
    [
        ((BLOCKED_SQL,), "validation", 2),
        ((BROKEN_SQL,), "execution", 2),
        ((None,), "no_sql", 1),
        ((EMPTY_SQL,), "empty", 2),  # the review returns the same SQL
        ((EMPTY_SQL, EMPTY_SQL_2), "empty", 2),  # a different query, still no rows
    ],
)
def test_each_trigger_escalates_to_the_large_tier(
    demo_db_url: str, cheap_sqls: tuple, reason: str, cheap_calls: int
) -> None:
    cheap, large = Scripted("cheap", *cheap_sqls), Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large))

    answer = qp.ask("Top customers")

    assert answer.rows[0]["customer_name"] == "Acme Corp"
    assert (answer.tier, answer.escalated, answer.escalation_reason) == ("large", True, reason)
    assert cheap.calls == cheap_calls
    # The large tier starts afresh with generate, not a repair of the cheap SQL.
    assert (large.generates, large.repairs) == (1, 0)
    generation_tiers = {r.tier for r in qp.get_audit_records() if r.operation == "generate_sql"}
    assert generation_tiers == {"cheap", "large"}


def test_disabled_trigger_does_not_escalate(demo_db_url: str) -> None:
    cheap, large = Scripted("cheap", None), Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large, escalate_on=["validation"]))

    with pytest.raises(ValueError, match="Could not generate SQL"):
        qp.ask("Top customers")

    assert large.calls == 0
    ask = next(r for r in qp.get_audit_records() if r.operation == "ask")
    assert (ask.tier, ask.escalated) == ("cheap", False)


def test_each_tier_keeps_its_own_attempt_budget(demo_db_url: str) -> None:
    cheap, large = Scripted("cheap", BLOCKED_SQL), Scripted("large", BLOCKED_SQL)
    # The client-wide max_generation_attempts does not cap a cascade.
    qp = QueryPilot.connect(
        demo_db_url, generator=_cascade(cheap, large, attempts=(3, 1)), max_generation_attempts=1
    )

    with pytest.raises(ValueError, match="SQL validation failed"):
        qp.ask("Top customers")

    assert (cheap.generates, cheap.repairs) == (1, 2)
    assert (large.generates, large.repairs) == (1, 0)


def test_cheap_empty_result_stands_when_the_large_tier_fails(demo_db_url: str) -> None:
    cheap, large = Scripted("cheap", EMPTY_SQL), Scripted("large", BLOCKED_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large))

    answer = qp.ask("Customers named Nobody")

    assert answer.rows == []
    assert answer.generated_sql == EMPTY_SQL
    assert (answer.tier, answer.escalated, answer.escalation_reason) == ("cheap", True, "empty")
    assert large.calls == 2


def test_plain_generator_reports_no_tier(demo_db_url: str) -> None:
    qp = QueryPilot.connect(demo_db_url, generator=Scripted("solo", GOOD_SQL))

    answer = qp.ask("Top customers")

    assert (answer.tier, answer.escalated) == (None, False)
    assert all(r.tier is None and r.escalated is None for r in qp.get_audit_records())


def test_direct_generate_uses_the_first_tier() -> None:
    cheap, large = Scripted("cheap", GOOD_SQL), Scripted("large", GOOD_SQL)

    _cascade(cheap, large).generate("q", DatabaseSchema(dialect="sqlite"), 10)

    assert (cheap.calls, large.calls) == (1, 0)


@pytest.mark.parametrize(
    ("tiers", "kwargs", "message"),
    [
        ([Scripted("a", GOOD_SQL)], {}, "at least two tiers"),
        ([Scripted("a", GOOD_SQL), Scripted("a", GOOD_SQL)], {}, "distinct names"),
        ([Scripted("a", GOOD_SQL), Scripted("b", GOOD_SQL)], {"escalate_on": ["vibes"]}, "Unknown escalation"),
    ],
)
def test_bad_cascades_are_rejected(tiers: list, kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        CascadeSQLGenerator(tiers, **kwargs)


def test_tier_needs_an_attempt() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        CascadeTier(Scripted("a", GOOD_SQL), max_attempts=0)


# --------------------------------------------------------------------- config and matrix


class _Usage:
    def __init__(self, prompt: int, completion: int) -> None:
        self.input_tokens = prompt
        self.output_tokens = completion


class _Block:
    type = "text"
    text = '{"sql": "SELECT 1", "explanation": "one"}'


class _Message:
    stop_reason = "end_turn"

    def __init__(self) -> None:
        self.content = [_Block()]
        self.usage = _Usage(1000, 100)


class _Messages:
    def create(self, **kwargs: Any) -> _Message:
        return _Message()


class _Client:
    def __init__(self) -> None:
        self.messages = _Messages()


def test_project_config_builds_a_cascade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "_default_anthropic_client", _Client)
    settings = GeneratorSettings.model_validate(
        {
            "cascade": [
                {"provider": "anthropic", "model": "claude-haiku-5-5", "thinking": "off"},
                {"provider": "anthropic", "model": "claude-sonnet-5-5", "max_attempts": 3},
            ],
            "escalate_on": ["validation", "execution"],
        }
    )

    generator = build_generator(settings)

    assert isinstance(generator, CascadeSQLGenerator)
    assert [t.label for t in generator.tiers] == [
        "anthropic:claude-haiku-5-5@nothink",
        "anthropic:claude-sonnet-5-5",
    ]
    assert [t.max_attempts for t in generator.tiers] == [2, 3]
    assert generator.escalate_on == {"validation", "execution"}


def test_project_config_rejects_auto_tiers_and_stray_escalate_on() -> None:
    with pytest.raises(ValueError, match="explicit provider"):
        build_generator(GeneratorSettings(cascade=[{"provider": "auto"}, {"provider": "demo"}]))
    with pytest.raises(ValueError, match="only with generator.cascade"):
        build_generator(GeneratorSettings(provider="demo", escalate_on=["empty"]))


def test_matrix_parses_cascades() -> None:
    specs = parse_generator_specs(
        "anthropic:claude-sonnet-5-5,anthropic:claude-haiku-5-5@nothink>anthropic:claude-sonnet-5-5"
    )

    assert specs[0] == GeneratorSpec("anthropic", "claude-sonnet-5-5")
    cascade = specs[1]
    assert isinstance(cascade, CascadeSpec)
    assert cascade.label == "anthropic:claude-haiku-5-5@nothink>anthropic:claude-sonnet-5-5"
    assert cascade.slug == "cascade__anthropic__claude-haiku-5-5_nothink_to_anthropic__claude-sonnet-5-5"


@pytest.mark.parametrize("value", ["anthropic>", ">anthropic", "anthropic>>openai"])
def test_matrix_rejects_incomplete_cascades(value: str) -> None:
    with pytest.raises(MatrixError, match="two or more tiers"):
        parse_generator_specs(value)


# --------------------------------------------------------------------- cost and evals


def _priced_cascade(*, shared: bool = False) -> CascadeSQLGenerator:
    haiku_client = _Client()
    sonnet_client = haiku_client if shared else _Client()
    return CascadeSQLGenerator(
        [
            AnthropicSQLGenerator(client=haiku_client, model="claude-haiku-5-5"),
            AnthropicSQLGenerator(client=sonnet_client, model="claude-sonnet-5-5"),
        ]
    )


def test_cascade_cost_is_priced_per_tier() -> None:
    cascade = _priced_cascade()
    tracker = cost_tracker_factory_for(cascade)()
    tracker.wrap(cascade)
    schema = DatabaseSchema(dialect="sqlite")
    try:
        cascade.tiers[0].generator.generate("q", schema, 10)
        cascade.tiers[0].generator.generate("q", schema, 10)
        cascade.tiers[1].generator.generate("q", schema, 10)
        tiers = tracker.tier_usage()
        usage = tracker.case_usage()
    finally:
        tracker.restore()

    # 1000 in / 100 out per call: haiku 0.00015, sonnet 0.003.
    assert tiers["claude-haiku-5-5"].estimated_usd == pytest.approx(0.0003)
    assert tiers["claude-sonnet-5-5"].estimated_usd == pytest.approx(0.003)
    assert usage.estimated_usd == pytest.approx(0.0033)
    assert usage.calls == 3


def test_cascade_cost_is_unknown_when_tiers_share_a_client() -> None:
    cascade = _priced_cascade(shared=True)
    tracker = cost_tracker_factory_for(cascade)()
    tracker.wrap(cascade)
    try:
        cascade.tiers[0].generator.generate("q", DatabaseSchema(dialect="sqlite"), 10)
        usage = tracker.case_usage()
    finally:
        tracker.restore()

    assert usage is not None and usage.estimated_usd is None


def test_suite_report_shows_escalation_rate_and_answers_by_tier(tmp_path: Path, demo_db_url: str) -> None:
    def case(case_id: str) -> BenchmarkCase:
        return BenchmarkCase(
            id=case_id,
            question=case_id,
            gold_sql=GOOD_SQL,
            fixture_db=demo_db_url,
        )

    class ByQuestion(Scripted):
        def _next(self, question: str) -> GeneratedSQL:
            sql = BLOCKED_SQL if question == "hard" else GOOD_SQL
            return GeneratedSQL(question=question, sql=sql)

    cascade = _cascade(ByQuestion("cheap"), Scripted("large", GOOD_SQL))
    suite = BenchmarkSuite(name="cascade", fixture_db=demo_db_url, cases=[case("easy"), case("hard")])

    report = run_suite(
        suite,
        qp_factory=lambda c: QueryPilot.connect(c.fixture_db, generator=cascade),
        cost_tracker_factory=cost_tracker_factory_for(cascade),
    )

    assert report.correctness_rate == 1.0
    assert report.escalation_rate == 0.5
    assert report.answers_by_tier == {"cheap": 1, "large": 1}
    assert report.escalation_reasons == {"validation": 1}
    hard = next(r for r in report.case_results if r.id == "hard")
    assert (hard.tier, hard.escalated, hard.escalation_reason) == ("large", True, "validation")
    # Stub tiers have no price, so the cost is unknown rather than $0.
    assert report.cost_by_tier == {"cheap": None, "large": None}

    from querypilot.evals.report import render_terminal

    text = render_terminal(report, color=False)
    assert "escalation rate       50.0%" in text
    assert "escalated on          validation=1" in text


def test_ask_database_tool_reports_the_tier(demo_db_url: str) -> None:
    cheap, large = Scripted("cheap", BLOCKED_SQL), Scripted("large", GOOD_SQL)
    qp = QueryPilot.connect(demo_db_url, generator=_cascade(cheap, large))

    payload = qp.handle_tool_call("ask_database", {"question": "Top customers"})

    assert payload["ok"] is True
    assert payload["tier"] == "large"
