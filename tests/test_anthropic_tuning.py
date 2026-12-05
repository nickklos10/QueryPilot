from __future__ import annotations

from typing import Any

import pytest

from querypilot.core.types import DatabaseSchema
from querypilot.evals.factory import build_generator
from querypilot.evals.matrix import GeneratorSpec, MatrixError, parse_generator_specs
from querypilot.generation import llm
from querypilot.generation.llm import (
    SQL_MAX_TOKENS,
    THINKING_MAX_TOKENS,
    AnthropicSQLGenerator,
)
from querypilot.project import GeneratorSettings
from querypilot.project import build_generator as build_project_generator

_SQL_JSON = '{"sql": "SELECT 1", "explanation": "one"}'


class _Block:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


class _Message:
    def __init__(self, text: str, stop_reason: str | None) -> None:
        self.content = [_Block(text)] if text else []
        self.stop_reason = stop_reason


class _Messages:
    def __init__(self, text: str, stop_reason: str | None) -> None:
        self._text = text
        self._stop_reason = stop_reason
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> _Message:
        self.calls.append(kwargs)
        return _Message(self._text, self._stop_reason)


class _Client:
    def __init__(self, text: str = _SQL_JSON, stop_reason: str | None = "end_turn") -> None:
        self.messages = _Messages(text, stop_reason)


def _request(model: str, **kwargs: Any) -> dict[str, Any]:
    client = _Client()
    generator = AnthropicSQLGenerator(client=client, model=model, **kwargs)
    generator.generate("q", DatabaseSchema(dialect="sqlite"), max_rows=10)
    return client.messages.calls[0]


def test_model_that_thinks_by_default_gets_a_thinking_sized_budget() -> None:
    request = _request("claude-haiku-5-5")

    assert "thinking" not in request
    assert "effort" not in request["output_config"]
    assert request["max_tokens"] == THINKING_MAX_TOKENS


def test_model_that_does_not_think_keeps_the_sql_budget() -> None:
    request = _request("claude-sonnet-4-6")

    assert "thinking" not in request
    assert request["max_tokens"] == SQL_MAX_TOKENS


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-haiku-5-5", {"type": "disabled"}),
        ("claude-sonnet-5", {"type": "disabled"}),
        ("claude-sonnet-5-5", {"type": "between_tools"}),
        ("us.anthropic.claude-sonnet-5-5", {"type": "between_tools"}),
        ("claude-sonnet-4-6", {"type": "disabled"}),
    ],
)
def test_thinking_off_is_sent_the_way_each_model_accepts(model: str, expected: dict) -> None:
    request = _request(model, thinking="off")

    assert request["thinking"] == expected
    assert request["max_tokens"] == SQL_MAX_TOKENS


def test_adaptive_thinking_and_effort_are_sent() -> None:
    request = _request("claude-sonnet-4-6", thinking="adaptive", effort="low")

    assert request["thinking"] == {"type": "adaptive"}
    assert request["output_config"]["effort"] == "low"
    assert request["max_tokens"] == THINKING_MAX_TOKENS


def test_explicit_max_tokens_wins() -> None:
    assert _request("claude-haiku-5-5", max_tokens=4000)["max_tokens"] == 4000


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-fable-5-2"])
def test_thinking_off_is_refused_where_the_model_cannot_disable_it(model: str) -> None:
    with pytest.raises(ValueError, match="cannot turn thinking off"):
        AnthropicSQLGenerator(client=_Client(), model=model, thinking="off")


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5"])
def test_thinking_off_is_refused_above_high_effort_where_the_api_rejects_it(model: str) -> None:
    with pytest.raises(ValueError, match="effort high or below"):
        AnthropicSQLGenerator(client=_Client(), model=model, thinking="off", effort="xhigh")


@pytest.mark.parametrize(("kwargs", "message"), [({"effort": "huge"}, "effort"), ({"thinking": "on"}, "thinking")])
def test_bad_options_are_rejected(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        AnthropicSQLGenerator(client=_Client(), model="claude-haiku-5-5", **kwargs)


def test_truncated_output_reports_max_tokens_not_invalid_json() -> None:
    client = _Client(text='{"sql": "SELECT', stop_reason="max_tokens")
    generator = AnthropicSQLGenerator(client=client, model="claude-haiku-5-5")

    generated = generator.generate("q", DatabaseSchema(dialect="sqlite"), max_rows=10)

    assert generated.sql is None
    assert "max_tokens (16000)" in generated.errors[0]


def test_refusal_is_reported() -> None:
    client = _Client(text="", stop_reason="refusal")
    generator = AnthropicSQLGenerator(client=client, model="claude-sonnet-5-5")

    generated = generator.generate("q", DatabaseSchema(dialect="sqlite"), max_rows=10)

    assert generated.sql is None
    assert "refusal" in generated.errors[0]


def test_factory_and_project_config_pass_tuning_to_anthropic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "_default_anthropic_client", _Client)

    from_factory = build_generator("anthropic", model="claude-haiku-5-5", effort="low", thinking="off")
    from_config = build_project_generator(
        GeneratorSettings(provider="anthropic", model="claude-sonnet-5-5", effort="medium")
    )

    assert (from_factory.effort, from_factory.thinking) == ("low", "off")
    assert (from_config.effort, from_config.thinking) == ("medium", "default")


def test_factory_rejects_tuning_for_other_providers() -> None:
    with pytest.raises(ValueError, match="anthropic generator only"):
        build_generator("demo", effort="low")


def test_matrix_specs_take_effort_and_thinking_options() -> None:
    specs = parse_generator_specs(
        "anthropic:claude-sonnet-5-5@low,anthropic:claude-haiku-5-5@nothink+medium,anthropic:claude-haiku-5-5"
    )

    assert specs == [
        GeneratorSpec("anthropic", "claude-sonnet-5-5", effort="low"),
        GeneratorSpec("anthropic", "claude-haiku-5-5", effort="medium", thinking="off"),
        GeneratorSpec("anthropic", "claude-haiku-5-5"),
    ]
    assert specs[1].label == "anthropic:claude-haiku-5-5@medium+nothink"
    assert specs[1].slug == "anthropic__claude-haiku-5-5_medium_nothink"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("anthropic:claude-haiku-5-5@fast", "Bad option"),
        ("anthropic:claude-haiku-5-5@low+high", "Bad option"),
        ("openai:gpt-5.5@low", "anthropic generators only"),
    ],
)
def test_matrix_spec_options_are_validated(value: str, message: str) -> None:
    with pytest.raises(MatrixError, match=message):
        parse_generator_specs(value)


def test_current_models_get_the_answer_as_schema_json() -> None:
    request = _request("claude-haiku-5-5", thinking="off")
    output_format = request["output_config"]["format"]
    assert output_format["type"] == "json_schema"
    assert output_format["schema"]["required"] == ["sql", "explanation"]
    assert output_format["schema"]["additionalProperties"] is False


def test_older_models_are_asked_for_json_in_the_prompt_only() -> None:
    assert "output_config" not in _request("claude-sonnet-4-20250514")


def test_json_wrapped_in_prose_is_still_read() -> None:
    from querypilot.generation.llm import _generated_from_text

    text = 'Here is the query:\n```json\n{"sql": "SELECT 1", "explanation": "one"}\n```\nIt counts rows.'
    assert _generated_from_text("q", text).sql == "SELECT 1"
    assert _generated_from_text("q", 'Sure. {"note": 1} then {"sql": "SELECT 2"}').sql == "SELECT 2"
    assert _generated_from_text("q", "no json here").sql is None
