"""Prompt caching (stable prefix, cache usage and pricing) and deterministic column repair."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from querypilot import QueryPilot
from querypilot.core.types import (
    ColumnSchema,
    DatabaseSchema,
    GeneratedSQL,
    TableSchema,
    ValidationResult,
)
from querypilot.evals.cost import (
    AnthropicCostTracker,
    OpenAICostTracker,
    TokenUsage,
    estimate_usd,
)
from querypilot.evals.pipeline import CaseResult
from querypilot.evals.suite_runner import _cache_stats
from querypilot.generation.llm import (
    AnthropicSQLGenerator,
    OpenAISQLGenerator,
    min_cacheable_tokens,
    supports_explicit_cache_breakpoints,
)
from querypilot.generation.prompt_builder import build_sql_generation_prompt
from querypilot.validation.autofix import fix_unknown_column


def _schema(columns: int = 4, hints: list[str] | None = None) -> DatabaseSchema:
    return DatabaseSchema(
        dialect="sqlite",
        tables=[
            TableSchema(
                name="customers",
                columns=[ColumnSchema(name="customer_name", type="TEXT")]
                + [ColumnSchema(name=f"metric_{i}", type="INTEGER") for i in range(columns)],
            )
        ],
        hints=hints or [],
    )


# --------------------------------------------------------------------- stable prefix


def test_prefix_is_byte_identical_across_questions_and_repairs() -> None:
    schema = _schema(hints=["Revenue is SUM(metric_0)"])
    first = build_sql_generation_prompt("How many customers?", schema, 100)
    second = build_sql_generation_prompt("Top customers by revenue", schema, 100)
    repair = build_sql_generation_prompt(
        "Top customers by revenue", schema, 100, validation_errors=["boom"], previous_sql="SELECT 1"
    )

    assert first.instructions == second.instructions == repair.instructions
    assert first.context == second.context == repair.context
    assert "Revenue is SUM(metric_0)" in first.context
    assert "How many customers?" not in first.context
    assert first.user_prompt.startswith(first.context)
    assert repair.request.startswith("Question: Top customers by revenue")
    assert "Previous SQL:\nSELECT 1" in repair.request


class _Messages:
    def __init__(self, usage: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._usage = usage

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        block = SimpleNamespace(type="text", text='{"sql": "SELECT 1", "explanation": "x"}')
        return SimpleNamespace(content=[block], stop_reason="end_turn", usage=self._usage)


def _anthropic(model: str, usage: Any = None) -> tuple[AnthropicSQLGenerator, _Messages]:
    messages = _Messages(usage)
    return AnthropicSQLGenerator(client=SimpleNamespace(messages=messages), model=model), messages


def test_anthropic_caches_the_schema_block_and_keeps_the_question_after_it() -> None:
    generator, messages = _anthropic("claude-haiku-5-5")
    schema = _schema(columns=400)

    generator.generate("q1", schema, 10)
    validation = ValidationResult(valid=False, readonly=True, errors=["boom"])
    generator.repair("q2", schema, 10, "SELECT 1", validation)

    first, second = messages.calls
    assert first["system"] == second["system"]
    context, request = first["messages"][0]["content"]
    assert context["cache_control"] == {"type": "ephemeral"}
    assert context == second["messages"][0]["content"][0]
    assert "cache_control" not in request
    assert request["text"].startswith("Question: q1")
    # Database text (sample values, comments) stays out of the system prompt.
    assert "CREATE TABLE" not in first["system"]


def test_anthropic_skips_the_marker_below_the_minimum_cacheable_length() -> None:
    generator, messages = _anthropic("claude-haiku-5-5")

    generator.generate("q", _schema(columns=1), 10)

    assert "cache_control" not in messages.calls[0]["messages"][0]["content"][0]


@pytest.mark.parametrize(
    ("model", "minimum"),
    [
        ("claude-haiku-5-5", 512),
        ("claude-sonnet-5-5", 512),
        ("claude-sonnet-5", 1024),
        ("claude-sonnet-4-20250514", 1024),
        ("claude-opus-4-5-20251101", 4096),
        ("us.anthropic.claude-opus-4-7", 2048),
        ("some-other-model", 0),
    ],
)
def test_minimum_cacheable_length_by_family(model: str, minimum: int) -> None:
    assert min_cacheable_tokens(model) == minimum


def test_openai_input_leads_with_the_schema_context() -> None:
    calls: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(output_text='{"sql": "SELECT 1", "explanation": "x"}')

    generator = OpenAISQLGenerator(client=SimpleNamespace(responses=SimpleNamespace(create=create)))
    generator.generate("q1", _schema(), 10)
    generator.generate("q2", _schema(), 10)

    first = build_sql_generation_prompt("q1", _schema(), 10)
    # No top-level instructions: GPT-6.2+ bills those uncached even on a cache hit.
    assert "instructions" not in calls[0]
    roles = [message["role"] for message in calls[0]["input"]]
    assert roles == ["developer", "user", "user"]
    texts = [[block["text"] for block in m["content"]] for m in calls[0]["input"]]
    assert texts == [[first.instructions], [first.context], [first.request]]
    assert texts[1][0].startswith("Schema (SQLite):")
    # The developer and schema messages are the cacheable prefix; only the request changes.
    assert calls[0]["input"][:2] == calls[1]["input"][:2]
    assert calls[0]["input"][2] != calls[1]["input"][2]


def test_openai_repair_keeps_the_cacheable_prefix() -> None:
    calls: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(output_text='{"sql": "SELECT 1", "explanation": "x"}')

    generator = OpenAISQLGenerator(client=SimpleNamespace(responses=SimpleNamespace(create=create)))
    generator.generate("q1", _schema(), 10)
    validation = ValidationResult(valid=False, readonly=True, errors=["Unknown column: nope"])
    generator.repair("q1", _schema(), 10, "SELECT nope FROM t", validation)

    assert calls[0]["input"][:2] == calls[1]["input"][:2]
    assert "SELECT nope FROM t" in calls[1]["input"][2]["content"][0]["text"]


def _openai_request(model: str) -> dict[str, Any]:
    calls: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(output_text='{"sql": "SELECT 1", "explanation": "x"}')

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    OpenAISQLGenerator(client=client, model=model).generate("q", _schema(), 10)
    return calls[0]


def test_openai_gpt_5_6_and_later_cache_the_prefix_with_an_explicit_breakpoint() -> None:
    # The implicit breakpoint lands after the question, so without this marker a
    # new question never hits the cache and every call pays the write rate.
    request = _openai_request("gpt-6.2-sol")

    assert request["prompt_cache_options"] == {"mode": "explicit"}
    developer, context, question = (message["content"] for message in request["input"])
    assert context[0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert "prompt_cache_breakpoint" not in developer[0]
    assert "prompt_cache_breakpoint" not in question[0]


@pytest.mark.parametrize("model", ["gpt-5.5", "gpt-4o-mini", "gpt-test"])
def test_openai_models_before_gpt_5_6_send_no_cache_options(model: str) -> None:
    request = _openai_request(model)

    assert "prompt_cache_options" not in request
    assert all(
        "prompt_cache_breakpoint" not in block
        for message in request["input"]
        for block in message["content"]
    )


@pytest.mark.parametrize(
    ("model", "supported"),
    [
        ("gpt-6.2-sol", True),
        ("gpt-6-astra", True),
        ("gpt-6.1-sol-healthcare", True),
        ("gpt-5.6-sol", True),
        ("gpt-7", True),
        ("gpt-5.5", False),
        ("gpt-5.5-pro", False),
        ("gpt-5", False),
        ("gpt-4o-mini", False),
        ("gpt-4.1", False),
        ("gpt-image-2.6-flare", False),
        ("chat-latest", False),
        ("llama3.1", False),
    ],
)
def test_explicit_cache_breakpoints_are_gated_to_gpt_5_6_and_later(model: str, supported: bool) -> None:
    assert supports_explicit_cache_breakpoints(model) is supported


# --------------------------------------------------------------------- cache usage and price


def _anthropic_usage(uncached: int, read: int, write: int, output: int) -> Any:
    return SimpleNamespace(
        input_tokens=uncached,
        output_tokens=output,
        cache_read_input_tokens=read,
        cache_creation_input_tokens=write,
    )


def test_anthropic_cache_usage_is_parsed_and_priced_per_part() -> None:
    generator, messages = _anthropic("claude-sonnet-5-5")
    tracker = AnthropicCostTracker()
    tracker.wrap(generator)
    try:
        messages._usage = _anthropic_usage(uncached=100, read=0, write=2000, output=50)
        generator.generate("q", _schema(), 10)
        messages._usage = _anthropic_usage(uncached=120, read=2000, write=0, output=50)
        generator.generate("q", _schema(), 10)
        last = tracker.last_usage()
        case = tracker.case_usage()
    finally:
        tracker.restore()

    assert (last.prompt_tokens, last.cache_read_tokens, last.cache_write_tokens) == (2120, 2000, 0)
    # Sonnet 5.5: $0.002 / 1K input, $0.010 / 1K output; reads 0.05x, writes 1.25x.
    assert last.estimated_usd == pytest.approx(0.12 * 0.002 + 2.0 * 0.002 * 0.05 + 0.05 * 0.010)
    assert (case.prompt_tokens, case.cache_read_tokens, case.cache_write_tokens) == (4220, 2000, 2000)
    write_call = 0.1 * 0.002 + 2.0 * 0.002 * 1.25 + 0.05 * 0.010
    assert case.estimated_usd == pytest.approx(write_call + last.estimated_usd)


def _openai_cached(usage: SimpleNamespace, model: str) -> TokenUsage:
    response = SimpleNamespace(output_text='{"sql": "SELECT 1", "explanation": "x"}', usage=usage)
    client = SimpleNamespace(responses=SimpleNamespace(create=lambda **_: response))
    generator = OpenAISQLGenerator(client=client, model=model)
    tracker = OpenAICostTracker()
    tracker.wrap(generator)
    try:
        generator.generate("q", _schema(), 10)
        return tracker.last_usage()
    finally:
        tracker.restore()


def test_openai_cache_reads_and_writes_are_recorded_and_priced_per_part() -> None:
    details = SimpleNamespace(cached_tokens=2048, cache_write_tokens=512)
    usage = SimpleNamespace(input_tokens=3000, output_tokens=40, input_tokens_details=details)

    seen = _openai_cached(usage, "gpt-6.2-sol")

    assert (seen.prompt_tokens, seen.cache_read_tokens, seen.cache_write_tokens) == (3000, 2048, 512)
    # gpt-6.2-sol: $0.002 / 1K input, $0.010 / 1K output; reads 0.05x, 30m writes 1.25x.
    expected = 0.44 * 0.002 + 2.048 * 0.002 * 0.05 + 0.512 * 0.002 * 1.25 + 0.04 * 0.010
    assert seen.estimated_usd == pytest.approx(round(expected, 6))
    assert seen.estimated_usd < estimate_usd("gpt-6.2-sol", 3000, 40)


def test_openai_cache_reads_without_reported_writes_still_get_the_read_discount() -> None:
    details = SimpleNamespace(cached_tokens=2048)
    usage = SimpleNamespace(input_tokens=3000, output_tokens=40, input_tokens_details=details)

    seen = _openai_cached(usage, "gpt-6-astra")

    assert (seen.cache_read_tokens, seen.cache_write_tokens) == (2048, None)
    # gpt-6-astra: $0.010 / 1K input, $0.050 / 1K output; reads 0.1x.
    assert seen.estimated_usd == pytest.approx(0.952 * 0.010 + 2.048 * 0.010 * 0.1 + 0.04 * 0.050)


def test_suite_cache_hit_rate_covers_cases_that_reported_cache_usage() -> None:
    def case(read: int | None, prompt: int) -> CaseResult:
        usage = TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=10,
            total_tokens=prompt + 10,
            cache_read_tokens=read,
            cache_write_tokens=0 if read is not None else None,
        )
        return CaseResult(id=str(prompt), passed=True, token_usage=usage)

    stats = _cache_stats([case(1500, 2000), case(500, 2000), case(None, 9999)])

    assert stats == {"cache_read_tokens": 2000, "cache_write_tokens": 0, "cache_hit_rate": 0.5}
    assert _cache_stats([case(None, 100)]) == {}


# --------------------------------------------------------------------- deterministic repair


def test_single_close_column_is_renamed() -> None:
    fix = fix_unknown_column(
        ["Unknown column: customer_nme"], _schema(), "SELECT c.customer_nme FROM customers AS c"
    )

    assert fix is not None
    assert (fix.column, fix.replacement) == ("customer_nme", "customer_name")
    assert fix.sql == "SELECT c.customer_name FROM customers AS c"


@pytest.mark.parametrize(
    ("errors", "sql"),
    [
        # Two close candidates: ambiguous.
        (["Unknown column: metric_"], "SELECT metric_ FROM customers"),
        # Too far for a rename (the model gets a "did you mean" hint instead).
        (["Unknown column: custmer"], "SELECT custmer FROM customers"),
        # More than one error.
        (
            ["Unknown column: customer_nme", "Unknown column: metric_9x"],
            "SELECT customer_nme, metric_9x FROM customers",
        ),
        # Not an unknown column.
        (["SELECT * is disabled"], "SELECT * FROM customers"),
        # The query reads no known table.
        (["Unknown column: customer_nme"], "SELECT customer_nme FROM nowhere"),
    ],
)
def test_rename_needs_one_unambiguous_match(errors: list[str], sql: str) -> None:
    assert fix_unknown_column(errors, _schema(), sql) is None


class _Scripted:
    def __init__(self, *sqls: str) -> None:
        self._sqls = list(sqls)
        self.calls = 0

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        self.calls += 1
        return GeneratedSQL(question=question, sql=self._sqls.pop(0))

    def repair(self, question, schema, max_rows, previous_sql, validation) -> GeneratedSQL:
        return self.generate(question, schema, max_rows)


def test_ask_fixes_a_misspelled_column_without_a_model_call(demo_db_url: str) -> None:
    generator = _Scripted("SELECT customer_nme FROM customers ORDER BY revenue DESC")
    qp = QueryPilot.connect(demo_db_url, generator=generator)

    answer = qp.ask("Customer names")

    assert answer.rows[0]["customer_name"] == "Acme Corp"
    assert generator.calls == 1
    assert answer.generated_sql == "SELECT customer_name FROM customers ORDER BY revenue DESC"
    repair = next(r for r in qp.get_audit_records() if r.operation == "repair_sql")
    assert repair.details == {
        "repair": "deterministic",
        "column": "customer_nme",
        "replacement": "customer_name",
    }
    qp.generator = _Scripted("SELECT customer_nme FROM customers")
    run = qp._generate_and_run("Customer names")
    assert (run.deterministic_repairs, run.repair_attempts) == (1, 0)
