from __future__ import annotations

import json
import re
from typing import Any

from pydantic import ValidationError

from querypilot.core.types import (
    DatabaseSchema,
    GeneratedSQL,
    MetricRequest,
    ValidationResult,
)
from querypilot.generation.prompt_builder import (
    SQLGenerationPrompt,
    build_sql_generation_prompt,
)

SQL_JSON_SCHEMA: dict[str, Any] = {
    "name": "querypilot_sql",
    "schema": {
        "type": "object",
        "properties": {
            "sql": {"type": "string"},
            "explanation": {"type": "string"},
        },
        "required": ["sql", "explanation"],
        "additionalProperties": False,
    },
    "strict": True,
}

_NULLABLE_STRINGS = {"type": "array", "items": {"type": "string"}}

# Used instead of SQL_JSON_SCHEMA when named metrics are offered: the model fills
# either ``sql`` or ``metric`` and sets the other to null.
METRIC_JSON_SCHEMA: dict[str, Any] = {
    "name": "querypilot_sql_or_metric",
    "schema": {
        "type": "object",
        "properties": {
            "sql": {"type": ["string", "null"]},
            "metric": {
                "anyOf": [
                    {"type": "null"},
                    {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "dimensions": _NULLABLE_STRINGS,
                            "filters": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "dimension": {"type": "string"},
                                        "op": {"type": "string"},
                                        "values": _NULLABLE_STRINGS,
                                    },
                                    "required": ["dimension", "op", "values"],
                                    "additionalProperties": False,
                                },
                            },
                            "time_grain": {"type": ["string", "null"]},
                            "limit": {"type": ["integer", "null"]},
                        },
                        "required": ["name", "dimensions", "filters", "time_grain", "limit"],
                        "additionalProperties": False,
                    },
                ]
            },
            "explanation": {"type": "string"},
        },
        "required": ["sql", "metric", "explanation"],
        "additionalProperties": False,
    },
    "strict": True,
}

# Default base URL for OpenAI-compatible local endpoints (Ollama's `/v1`).
DEFAULT_LOCAL_BASE_URL = "http://localhost:11434/v1"


class OpenAISQLGenerator:
    def __init__(
        self,
        client: Any | None = None,
        model: str = "gpt-6.2-sol",
        max_output_tokens: int = 800,
    ) -> None:
        self.client = client or _default_openai_client()
        self.model = model
        self.max_output_tokens = max_output_tokens

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        return self._create(question, build_sql_generation_prompt(question, schema, max_rows))

    def sample(
        self, question: str, schema: DatabaseSchema, max_rows: int, *, temperature: float
    ) -> GeneratedSQL:
        """A voting candidate: ``generate`` at ``temperature`` where the model accepts one.

        GPT-5 and later reasoning models reject ``temperature``; they are sampled
        at their default, which already varies between calls.
        """
        prompt = build_sql_generation_prompt(question, schema, max_rows)
        return self._create(question, prompt, temperature=temperature if self._takes_temperature else None)

    @property
    def _takes_temperature(self) -> bool:
        match = _OPENAI_FAMILY.match(self.model)
        return match is not None and int(match.group(1)) < 5

    def repair(
        self,
        question: str,
        schema: DatabaseSchema,
        max_rows: int,
        previous_sql: str,
        validation: ValidationResult,
    ) -> GeneratedSQL:
        prompt = build_sql_generation_prompt(
            question,
            schema,
            max_rows,
            validation_errors=validation.errors,
            previous_sql=previous_sql,
        )
        return self._create(question, prompt)

    def _create(
        self, question: str, prompt: SQLGenerationPrompt, *, temperature: float | None = None
    ) -> GeneratedSQL:
        explicit = supports_explicit_cache_breakpoints(self.model)
        request: dict[str, Any] = {
            "model": self.model,
            "input": _openai_input(prompt, explicit_breakpoint=explicit),
            "max_output_tokens": self.max_output_tokens,
            "text": {"format": {"type": "json_schema", **(METRIC_JSON_SCHEMA if prompt.metrics else SQL_JSON_SCHEMA)}},
        }
        if explicit:
            # Explicit-only mode: cache exactly the prefix that ends at the
            # breakpoint, and do not write the per-call request (it would be
            # billed at the write rate and never reused).
            request["prompt_cache_options"] = {"mode": "explicit"}
        if temperature is not None:
            request["temperature"] = temperature
        response = self.client.responses.create(**request)
        return _generated_from_text(question, _extract_openai_text(response))


_OPENAI_FAMILY = re.compile(r"gpt-(\d+)(?:\.(\d+))?(?![\d.])")


def supports_explicit_cache_breakpoints(model: str) -> bool:
    """Whether OpenAI accepts ``prompt_cache_breakpoint`` for ``model`` (GPT-5.6 and later)."""
    match = _OPENAI_FAMILY.match(model)
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2) or 0)) >= (5, 6)


def _openai_input(
    prompt: SQLGenerationPrompt, *, explicit_breakpoint: bool = False
) -> list[dict[str, Any]]:
    """Responses API ``input`` ordered for OpenAI's automatic prefix caching.

    The instructions go in a leading developer message rather than top-level
    ``instructions``: from GPT-6.2 on, top-level instructions are appended after
    ``input`` and billed at the uncached rate even on a cache hit. The schema
    context is its own user message, not part of the developer message: it
    carries stored values and comments from the database, which stay data. Both
    are byte-identical across questions and repairs; the per-call request in the
    last message is the only part that changes.

    With ``explicit_breakpoint`` the schema block carries an explicit cache
    breakpoint. OpenAI stores cache entries only where a write ends, and the
    implicit breakpoint falls after the request, so without it a new question
    never matches and every call writes the whole prompt at the cache-write
    rate (measured on gpt-6.2-sol: 0 tokens read, every prompt token written).
    """
    context: dict[str, Any] = {"type": "input_text", "text": prompt.context}
    if explicit_breakpoint:
        context["prompt_cache_breakpoint"] = {"mode": "explicit"}
    return [
        {"role": "developer", "content": [{"type": "input_text", "text": prompt.instructions}]},
        {"role": "user", "content": [context]},
        {"role": "user", "content": [{"type": "input_text", "text": prompt.request}]},
    ]


class OpenAICompatibleSQLGenerator(OpenAISQLGenerator):
    """SQL generator for OpenAI-compatible local endpoints.

    Targets servers that expose the OpenAI Chat Completions API over a local
    ``base_url`` — Ollama (``http://localhost:11434/v1``), vLLM, LM Studio, and
    llama.cpp's server. It reuses the OpenAI extra (no new dependency) and the
    same schema-scoped prompt + JSON parsing as :class:`OpenAISQLGenerator`,
    but talks Chat Completions (which local servers implement) instead of the
    Responses API, and makes the API key optional — local servers ignore it,
    yet the ``openai`` client rejects an empty string, so a harmless placeholder
    is used when none is supplied.
    """

    def __init__(
        self,
        client: Any | None = None,
        model: str = "llama3.1",
        max_output_tokens: int = 800,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self.client = client or _default_openai_compatible_client(base_url, api_key)
        self.model = model
        self.max_output_tokens = max_output_tokens

    @property
    def _takes_temperature(self) -> bool:
        return True

    def _create(
        self, question: str, prompt: SQLGenerationPrompt, *, temperature: float | None = None
    ) -> GeneratedSQL:
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_output_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": prompt.instructions},
                {"role": "user", "content": prompt.user_prompt},
            ],
        }
        if temperature is not None:
            request["temperature"] = temperature
        response = self.client.chat.completions.create(**request)
        return _generated_from_text(question, _extract_chat_completion_text(response))


EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
THINKING_MODES = ("default", "adaptive", "off")

# Output budget when the model does not think: SQL plus a one-line explanation.
SQL_MAX_TOKENS = 800
# Output budget when the model thinks. Thinking tokens count against
# max_tokens, so the SQL-sized budget would cut the answer off. This is a cap,
# not a cost: only the tokens generated are billed.
THINKING_MAX_TOKENS = 16000

# Model families that think when the request leaves ``thinking`` out.
_THINKS_BY_DEFAULT = (
    "claude-fable",
    "claude-mythos",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
)
# Families that take structured outputs (``output_config.format``): the answer is
# then always JSON matching the schema, never prose around it.
_STRUCTURED_OUTPUTS = (
    "claude-fable",
    "claude-mythos",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-opus-4-5",
    "claude-sonnet-4-6",
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
)
# Families that reject every way of turning thinking off (lower effort instead).
_CANNOT_DISABLE = ("claude-fable", "claude-mythos", "claude-opus-5-5")
# Families that turn thinking off with ``between_tools`` (``disabled`` is a 400).
_OFF_IS_BETWEEN_TOOLS = ("claude-sonnet-5-5",)
# Families that accept thinking off only at effort ``high`` or below.
_OFF_NEEDS_EFFORT_AT_MOST_HIGH = ("claude-haiku-5", "claude-opus-5", "claude-sonnet-5-5")


class AnthropicSQLGenerator:
    """Generate SQL with the Anthropic Messages API.

    ``effort`` sets ``output_config.effort`` (``low`` .. ``max``); ``None``
    keeps the model's default. ``thinking`` is ``"default"`` (send nothing, so
    the model's own default applies), ``"adaptive"``, or ``"off"`` (sent the way
    the model accepts it: ``between_tools`` on Sonnet 5.5, ``disabled``
    elsewhere; refused for models that cannot turn it off). ``max_tokens``
    defaults to a SQL-sized budget, or a larger one when the model will think.
    """

    def __init__(
        self,
        client: Any | None = None,
        model: str = "claude-sonnet-4-20250514",
        max_tokens: int | None = None,
        effort: str | None = None,
        thinking: str | None = None,
    ) -> None:
        mode = (thinking or "default").lower()
        if mode not in THINKING_MODES:
            raise ValueError(f"thinking must be one of {', '.join(THINKING_MODES)}; got {thinking!r}.")
        if effort is not None and effort not in EFFORT_LEVELS:
            raise ValueError(f"effort must be one of {', '.join(EFFORT_LEVELS)}; got {effort!r}.")
        self.model = model
        self.effort = effort
        self.thinking = mode
        self._thinking_param = _thinking_param(model, mode, effort)
        self.thinks = mode == "adaptive" or (mode == "default" and _in_family(model, _THINKS_BY_DEFAULT))
        self.max_tokens = max_tokens or (THINKING_MAX_TOKENS if self.thinks else SQL_MAX_TOKENS)
        self.structured = _in_family(model, _STRUCTURED_OUTPUTS)
        self.client = client or _default_anthropic_client()

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        return self._create(question, build_sql_generation_prompt(question, schema, max_rows))

    def repair(
        self,
        question: str,
        schema: DatabaseSchema,
        max_rows: int,
        previous_sql: str,
        validation: ValidationResult,
    ) -> GeneratedSQL:
        prompt = build_sql_generation_prompt(
            question,
            schema,
            max_rows,
            validation_errors=validation.errors,
            previous_sql=previous_sql,
        )
        return self._create(question, prompt)

    def _create(self, question: str, prompt: SQLGenerationPrompt) -> GeneratedSQL:
        # The schema context is the first block of the user turn, not part of the
        # system prompt: it carries stored values and comments from the database,
        # which stay data. A cache breakpoint on it caches the system prompt and
        # the schema together; the question and repair feedback follow it.
        context_block: dict[str, Any] = {"type": "text", "text": prompt.context}
        if _cacheable(self.model, prompt.instructions + prompt.context):
            context_block["cache_control"] = {"type": "ephemeral"}
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": prompt.instructions,
            "messages": [
                {
                    "role": "user",
                    "content": [context_block, {"type": "text", "text": prompt.request}],
                }
            ],
        }
        if self._thinking_param is not None:
            request["thinking"] = self._thinking_param
        output_config: dict[str, Any] = {}
        if self.effort is not None:
            output_config["effort"] = self.effort
        if self.structured:
            schema = METRIC_JSON_SCHEMA if prompt.metrics else SQL_JSON_SCHEMA
            output_config["format"] = {"type": "json_schema", "schema": schema["schema"]}
        if output_config:
            request["output_config"] = output_config
        message = self.client.messages.create(**request)

        stop_reason = getattr(message, "stop_reason", None)
        if stop_reason == "max_tokens":
            return GeneratedSQL(
                question=question,
                sql=None,
                errors=[
                    (
                        f"LLM output stopped at max_tokens ({self.max_tokens}) before the "
                        "answer finished. Raise max_tokens or lower effort."
                    )
                ],
            )
        if stop_reason == "refusal":
            return GeneratedSQL(
                question=question,
                sql=None,
                errors=["LLM declined the request (stop_reason: refusal)."],
            )
        return _generated_from_text(question, _extract_anthropic_text(message))


# Minimum cacheable prompt length in tokens, by model family (longest prefix
# wins). Shorter prefixes are not cached even with a breakpoint, so the marker
# is left off. Source: Anthropic prompt caching docs.
_MIN_CACHEABLE_TOKENS: dict[str, int] = {
    "claude-fable": 512,
    "claude-mythos": 512,
    "claude-opus-5-5": 512,
    "claude-opus-5": 512,
    "claude-sonnet-5-5": 512,
    "claude-haiku-5-5": 512,
    "claude-sonnet-5": 1024,
    "claude-opus-4-8": 1024,
    "claude-sonnet-4-6": 1024,
    "claude-sonnet-4-5": 1024,
    "claude-opus-4-1": 1024,
    "claude-opus-4": 1024,
    "claude-sonnet-4": 1024,
    "claude-opus-4-7": 2048,
    "claude-haiku-3-5": 2048,
    "claude-opus-4-6": 4096,
    "claude-opus-4-5": 4096,
    "claude-haiku-4-5": 4096,
}
# Characters per token assumed when sizing a prefix. Schema DDL runs at about 3-4;
# the low end overestimates tokens, so a borderline prefix still gets a marker
# (a marker on a too-short prefix is ignored, not billed).
_CHARS_PER_TOKEN = 3


def min_cacheable_tokens(model: str) -> int:
    """The model's minimum cacheable prefix in tokens; 0 when the model is not in the table."""
    name = _model_family(model)
    for family in sorted(_MIN_CACHEABLE_TOKENS, key=len, reverse=True):
        if name == family or name.startswith(f"{family}-"):
            return _MIN_CACHEABLE_TOKENS[family]
    return 0


def _cacheable(model: str, prefix: str) -> bool:
    return len(prefix) / _CHARS_PER_TOKEN >= min_cacheable_tokens(model)


def _model_family(model: str) -> str:
    # Platform ids such as "us.anthropic.claude-..." carry a prefix.
    index = model.find("claude-")
    return model[index:] if index >= 0 else model


def _in_family(model: str, families: tuple[str, ...]) -> bool:
    name = _model_family(model)
    return any(name == family or name.startswith(f"{family}-") for family in families)


def _thinking_param(model: str, mode: str, effort: str | None) -> dict[str, Any] | None:
    if mode == "default":
        return None
    if mode == "adaptive":
        return {"type": "adaptive"}
    if _in_family(model, _CANNOT_DISABLE):
        raise ValueError(f"{model} cannot turn thinking off; use a lower effort instead.")
    if effort in ("xhigh", "max") and _in_family(model, _OFF_NEEDS_EFFORT_AT_MOST_HIGH):
        raise ValueError(f"{model} accepts thinking off only at effort high or below; got {effort!r}.")
    if _in_family(model, _OFF_IS_BETWEEN_TOOLS):
        return {"type": "between_tools"}
    return {"type": "disabled"}


def _generated_from_text(question: str, text: str) -> GeneratedSQL:
    try:
        payload = json.loads(_strip_code_fence(text))
    except json.JSONDecodeError as exc:
        # A model without structured outputs may put a sentence or a code fence
        # around the JSON; use the object it wrote.
        payload = _embedded_json(text)
        if payload is None:
            return GeneratedSQL(
                question=question,
                sql=None,
                errors=[f"LLM response was not valid JSON: {exc}"],
            )

    if not isinstance(payload, dict):
        return GeneratedSQL(question=question, sql=None, errors=["LLM response was not a JSON object."])
    explanation = payload.get("explanation")
    explanation = explanation if isinstance(explanation, str) else None
    metric = payload.get("metric")
    if isinstance(metric, dict):
        try:
            request = MetricRequest.model_validate(metric)
        except ValidationError as exc:
            message = "; ".join(error["msg"] for error in exc.errors())
            return GeneratedSQL(question=question, sql=None, errors=[f"LLM metric request was invalid: {message}"])
        return GeneratedSQL(question=question, sql=None, metric=request, explanation=explanation)
    sql = payload.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        return GeneratedSQL(question=question, sql=None, errors=["LLM response did not include SQL."])
    return GeneratedSQL(question=question, sql=sql.strip(), explanation=explanation)


def _embedded_json(text: str) -> dict[str, Any] | None:
    """The first JSON object in ``text`` that has ``sql`` or ``metric``, or None."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and ("sql" in value or "metric" in value):
            return value
    return None


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.DOTALL)
    return match.group(1).strip() if match else stripped


def _extract_openai_text(response: Any) -> str:
    output_text = getattr(response, "output_text", None)
    if isinstance(output_text, str):
        return output_text
    output = getattr(response, "output", None)
    if isinstance(output, list):
        for item in output:
            for content in getattr(item, "content", []) or []:
                text = getattr(content, "text", None)
                if isinstance(text, str):
                    return text
    return str(response)


def _extract_chat_completion_text(response: Any) -> str:
    choices = getattr(response, "choices", None)
    if isinstance(choices, list) and choices:
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", None)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            chunks: list[str] = []
            for part in content:
                text = getattr(part, "text", None)
                if isinstance(text, str):
                    chunks.append(text)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    chunks.append(part["text"])
            if chunks:
                return "".join(chunks)
    return str(response)


def _extract_anthropic_text(message: Any) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            text = getattr(block, "text", None)
            if isinstance(text, str):
                chunks.append(text)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                chunks.append(block["text"])
        if chunks:
            return "".join(chunks)
    return str(message)


def _default_openai_client() -> Any:
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise ImportError("Install querypilot[openai] to use OpenAISQLGenerator.") from exc
    return OpenAI()


def _default_openai_compatible_client(base_url: str | None, api_key: str | None) -> Any:
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise ImportError(
            "Install querypilot[openai] to use OpenAICompatibleSQLGenerator."
        ) from exc
    return OpenAI(
        base_url=base_url or DEFAULT_LOCAL_BASE_URL,
        # Local servers ignore the key, but the openai client rejects an empty
        # string, so fall back to a harmless placeholder when none is given.
        api_key=api_key or "not-needed",
    )


def _default_anthropic_client() -> Any:
    try:
        import anthropic
    except ImportError as exc:
        raise ImportError("Install querypilot[anthropic] to use AnthropicSQLGenerator.") from exc
    return anthropic.Anthropic()
