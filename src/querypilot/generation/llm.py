from __future__ import annotations

import json
import re
from typing import Any

from querypilot.core.types import DatabaseSchema, GeneratedSQL, ValidationResult
from querypilot.generation.prompt_builder import build_sql_generation_prompt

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

# Default base URL for OpenAI-compatible local endpoints (Ollama's `/v1`).
DEFAULT_LOCAL_BASE_URL = "http://localhost:11434/v1"


class OpenAISQLGenerator:
    def __init__(
        self,
        client: Any | None = None,
        model: str = "gpt-5.1",
        max_output_tokens: int = 800,
    ) -> None:
        self.client = client or _default_openai_client()
        self.model = model
        self.max_output_tokens = max_output_tokens

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        prompt = build_sql_generation_prompt(question, schema, max_rows)
        return self._create(question, prompt.instructions, prompt.user_prompt)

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
        return self._create(question, prompt.instructions, prompt.user_prompt)

    def _create(self, question: str, instructions: str, user_prompt: str) -> GeneratedSQL:
        response = self.client.responses.create(
            model=self.model,
            instructions=instructions,
            input=user_prompt,
            max_output_tokens=self.max_output_tokens,
            text={"format": {"type": "json_schema", **SQL_JSON_SCHEMA}},
        )
        return _generated_from_text(question, _extract_openai_text(response))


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

    def _create(self, question: str, instructions: str, user_prompt: str) -> GeneratedSQL:
        response = self.client.chat.completions.create(
            model=self.model,
            max_tokens=self.max_output_tokens,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": instructions},
                {"role": "user", "content": user_prompt},
            ],
        )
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
        self.client = client or _default_anthropic_client()

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        prompt = build_sql_generation_prompt(question, schema, max_rows)
        return self._create(question, prompt.instructions, prompt.user_prompt)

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
        return self._create(question, prompt.instructions, prompt.user_prompt)

    def _create(self, question: str, system_prompt: str, user_prompt: str) -> GeneratedSQL:
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        if self._thinking_param is not None:
            request["thinking"] = self._thinking_param
        if self.effort is not None:
            request["output_config"] = {"effort": self.effort}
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
        return GeneratedSQL(
            question=question,
            sql=None,
            errors=[f"LLM response was not valid JSON: {exc}"],
        )

    sql = payload.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        return GeneratedSQL(question=question, sql=None, errors=["LLM response did not include SQL."])
    explanation = payload.get("explanation")
    return GeneratedSQL(
        question=question,
        sql=sql.strip(),
        explanation=explanation if isinstance(explanation, str) else None,
    )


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
