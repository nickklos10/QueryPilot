from __future__ import annotations

import threading
import warnings
from typing import Any, Protocol

from pydantic import BaseModel

# Per-token API prices as (input_per_1k_usd, output_per_1k_usd).
#
# Verify against the source pages before editing — prices change and models get
# delisted. Numbers no longer quoted on an official page are dropped rather than
# kept on stale figures.
#   OpenAI:    https://developers.openai.com/api/docs/pricing
#   Anthropic: https://platform.claude.com/docs/en/about-claude/pricing
# OpenAI as of 2026-07-11, Anthropic as of 2026-11-03. The official pages quote
# USD per 1M tokens; the values below are per 1K (divide by 1000). Keys are model-id families; dated snapshots such
# as "gpt-5.4-nano-2026-03-17" resolve to their family price via the
# longest-prefix fallback in ``_resolve_pricing``. Models absent from the table
# warn once and are costed at $0 (see ``estimate_usd``).
MODEL_PRICING: dict[str, tuple[float, float]] = {
    # OpenAI — https://developers.openai.com/api/docs/pricing
    "gpt-5.6-sol": (0.005, 0.030),
    "gpt-5.6-terra": (0.0025, 0.015),
    "gpt-5.6-luna": (0.001, 0.006),
    "gpt-5.5-pro": (0.030, 0.180),
    "gpt-5.5": (0.005, 0.030),
    "gpt-5.4": (0.0025, 0.015),
    "gpt-5.4-mini": (0.00075, 0.0045),
    "gpt-5.4-nano": (0.0002, 0.00125),
    # Anthropic — https://platform.claude.com/docs/en/about-claude/pricing
    "claude-opus-5-5": (0.004, 0.020),
    "claude-opus-5": (0.005, 0.025),
    "claude-opus-4-8": (0.005, 0.025),
    "claude-opus-4-7": (0.005, 0.025),
    "claude-sonnet-5-5": (0.002, 0.010),
    "claude-sonnet-5": (0.002, 0.010),
    "claude-sonnet-4-6": (0.003, 0.015),
    "claude-sonnet-4-20250514": (0.003, 0.015),
    # Haiku 5.5 rate for prompts up to 100K tokens; longer prompts bill at
    # (0.0005, 0.0025), which QueryPilot's schema-sized prompts do not reach.
    "claude-haiku-5-5": (0.0001, 0.0005),
    "claude-haiku-4-5": (0.001, 0.005),
}


class TokenUsage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    model: str | None = None
    estimated_usd: float | None = None
    # Model calls summed into this usage (``case_usage``); ``None`` for
    # single-call usage and for reports written before this field existed.
    calls: int | None = None


class CostTracker(Protocol):
    def wrap(self, generator: Any) -> Any:
        ...

    def restore(self) -> None:
        ...

    def last_usage(self) -> TokenUsage | None:
        ...

    def reset(self) -> None:
        ...


class NullCostTracker:
    def wrap(self, generator: Any) -> Any:
        return generator

    def restore(self) -> None:
        pass

    def last_usage(self) -> TokenUsage | None:
        return None

    def reset(self) -> None:
        pass


class _ResponseCapture:
    """Pass-through proxy for an SDK ``create`` namespace that records responses.

    One proxy is installed per namespace and shared by every tracker wrapping
    it. Each tracker registers a sink for its own thread, so eval workers that
    share one generator (``run_suite(max_workers>1)``) each see only their own
    case's calls. Calls made on a thread with no registered sink are not
    recorded.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._sinks: dict[int, list] = {}

    @property
    def __querypilot_inner__(self) -> Any:
        return self._inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def create(self, *args: Any, **kwargs: Any) -> Any:
        response = self._inner.create(*args, **kwargs)
        sink = self._sinks.get(threading.get_ident())
        if sink is not None:
            sink.append(response)
        return response


_INSTALL_LOCK = threading.Lock()


def _unwrap(namespace: Any) -> Any:
    while isinstance(namespace, _ResponseCapture):
        namespace = namespace.__querypilot_inner__
    return namespace


class _CapturingTracker:
    """Shared wrap/restore and usage accounting for the SDK-backed trackers.

    Subclasses name the namespace to proxy (``_namespace_path``) and the usage
    attribute names, and may override the pricing hooks.
    """

    _namespace_path: tuple[str, ...] = ()
    _prompt_attr = "input_tokens"
    _completion_attr = "output_tokens"

    def __init__(self) -> None:
        self._captured: list[Any] = []
        self._model: str | None = None
        self._wrapped: tuple[Any, str, _ResponseCapture] | None = None

    def wrap(self, generator: Any) -> Any:
        self._model = getattr(generator, "model", None)
        owner: Any = getattr(generator, "client", None)
        for attr in self._namespace_path[:-1]:
            owner = getattr(owner, attr, None)
        attr = self._namespace_path[-1]
        if owner is None or not hasattr(owner, attr):
            return generator
        with _INSTALL_LOCK:
            current = getattr(owner, attr)
            if not isinstance(current, _ResponseCapture):
                current = _ResponseCapture(current)
                setattr(owner, attr, current)
            current._sinks[threading.get_ident()] = self._captured
        self._wrapped = (owner, attr, current)
        return generator

    def restore(self) -> None:
        if self._wrapped is None:
            return
        owner, attr, capture = self._wrapped
        with _INSTALL_LOCK:
            if capture._sinks.get(threading.get_ident()) is self._captured:
                del capture._sinks[threading.get_ident()]
            if not capture._sinks and getattr(owner, attr) is capture:
                setattr(owner, attr, capture.__querypilot_inner__)
        self._wrapped = None

    def reset(self) -> None:
        self._captured.clear()

    def call_count(self) -> int:
        """Model calls recorded since the last ``reset``."""
        return len(self._captured)

    def last_usage(self) -> TokenUsage | None:
        """Usage of the most recent call only."""
        if not self._captured:
            return None
        counts = self._tokens(self._captured[-1])
        if counts is None:
            return None
        prompt, completion = counts
        return TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            model=self._model,
            estimated_usd=self._price(prompt, completion),
        )

    def case_usage(self) -> TokenUsage | None:
        """Usage summed over every call since the last ``reset``.

        A case can make several calls (generation, repairs, the empty-result
        review). ``estimated_usd`` is ``None`` when any call lacked usage or the
        model has no price, so a partial sum is never reported as the cost.
        """
        if not self._captured:
            return None
        prompt = completion = 0
        complete = True
        for response in self._captured:
            counts = self._tokens(response)
            if counts is None:
                complete = False
                continue
            prompt += counts[0]
            completion += counts[1]
        estimated = self._case_price(prompt, completion) if complete else None
        return TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            model=self._model,
            estimated_usd=estimated,
            calls=len(self._captured),
        )

    def _tokens(self, response: Any) -> tuple[int, int] | None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return None
        prompt = _coerce_int(getattr(usage, self._prompt_attr, None))
        completion = _coerce_int(getattr(usage, self._completion_attr, None))
        if prompt is None and completion is None:
            return None
        return prompt or 0, completion or 0

    def _price(self, prompt: int, completion: int) -> float | None:
        return estimate_usd(self._model, prompt, completion)

    def _case_price(self, prompt: int, completion: int) -> float | None:
        if self._model is None:
            return None
        if _resolve_pricing(self._model) is None:
            _warn_unknown_model(self._model)
            return None
        return estimate_usd(self._model, prompt, completion)


class OpenAICostTracker(_CapturingTracker):
    _namespace_path = ("responses",)


class LocalCostTracker(_CapturingTracker):
    """Cost tracker for OpenAI-compatible local endpoints (Ollama, vLLM, ...).

    Wraps the Chat Completions surface to capture token usage when the server
    reports it, but always reports ``$0`` — local inference is free, so a dollar
    estimate would be noise (and would be *wrong* if the served model name
    happened to collide with a hosted-pricing entry in ``MODEL_PRICING``).
    """

    _namespace_path = ("chat", "completions")
    _prompt_attr = "prompt_tokens"
    _completion_attr = "completion_tokens"

    def _price(self, prompt: int, completion: int) -> float | None:
        return 0.0  # local inference is free

    def _case_price(self, prompt: int, completion: int) -> float | None:
        return 0.0


class AnthropicCostTracker(_CapturingTracker):
    _namespace_path = ("messages",)


class CascadeCostTracker:
    """Cost tracker for a ``CascadeSQLGenerator``: one tracker per tier, summed.

    Each tier's calls are priced at that tier's model, and ``tier_usage``
    splits the case's usage by tier. Two tiers sharing one SDK client cannot
    be told apart (their calls land in one capture), so the cost is reported
    as unknown rather than attributed to the wrong model.
    """

    def __init__(self, trackers: list[tuple[str, Any]]) -> None:
        self._trackers = trackers
        self._shared_client = False

    def wrap(self, generator: Any) -> Any:
        tiers = getattr(generator, "tiers", ())
        clients = [getattr(tier.generator, "client", None) for tier in tiers]
        present = [id(client) for client in clients if client is not None]
        self._shared_client = len(present) != len(set(present))
        for (_, tracker), tier in zip(self._trackers, tiers):
            tracker.wrap(tier.generator)
        return generator

    def restore(self) -> None:
        for _, tracker in self._trackers:
            tracker.restore()

    def reset(self) -> None:
        for _, tracker in self._trackers:
            tracker.reset()

    def call_count(self) -> int | None:
        counts = [_call_count(tracker) for _, tracker in self._trackers]
        return None if any(count is None for count in counts) else sum(counts)  # type: ignore[misc]

    def last_usage(self) -> TokenUsage | None:
        return None

    def tier_usage(self) -> dict[str, TokenUsage | None]:
        """Usage per tier for tiers that made calls; ``None`` where it is unknown."""
        usage: dict[str, TokenUsage | None] = {}
        for label, tracker in self._trackers:
            calls = _call_count(tracker)
            if calls == 0:
                continue
            case_usage = getattr(tracker, "case_usage", None)
            tier = case_usage() if case_usage is not None else None
            if tier is not None and self._shared_client:
                tier = tier.model_copy(update={"estimated_usd": None})
            usage[label] = tier
        return usage

    def case_usage(self) -> TokenUsage | None:
        tiers = self.tier_usage()
        if not tiers:
            return None
        known = [usage for usage in tiers.values() if usage is not None]
        prompt = sum(usage.prompt_tokens for usage in known)
        completion = sum(usage.completion_tokens for usage in known)
        complete = len(known) == len(tiers) and all(u.estimated_usd is not None for u in known)
        return TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            model=" > ".join(label for label, _ in self._trackers),
            estimated_usd=round(sum(u.estimated_usd or 0.0 for u in known), 6) if complete else None,
            calls=self.call_count(),
        )


def _call_count(tracker: Any) -> int | None:
    count = getattr(tracker, "call_count", None)
    return count() if callable(count) else None


# Unknown-model names already warned about, so the warning fires once per model
# rather than once per priced request.
_WARNED_UNKNOWN_MODELS: set[str] = set()


def _resolve_pricing(model: str) -> tuple[float, float] | None:
    """Resolve a model id to ``(input_per_1k, output_per_1k)``.

    Exact table entries win. Otherwise fall back to the longest family key that
    ``model`` extends on a hyphen boundary, so dated snapshots like
    ``gpt-5.4-nano-2026-03-17`` inherit their family price without a dedicated
    entry. Matching on the boundary keeps ``gpt-5.4`` from swallowing a
    hypothetical ``gpt-5.45``.
    """
    exact = MODEL_PRICING.get(model)
    if exact is not None:
        return exact
    best: tuple[float, float] | None = None
    best_len = -1
    for key, price in MODEL_PRICING.items():
        if model.startswith(f"{key}-") and len(key) > best_len:
            best = price
            best_len = len(key)
    return best


def _warn_unknown_model(model: str) -> None:
    """Warn (once per model) that a model has no pricing entry.

    A real eval run silently reported ``$0.0000`` for a model missing from
    ``MODEL_PRICING``; the warning keeps cost-per-query honest while callers
    still get a number back so reports don't crash. ``LocalCostTracker`` and
    ``NullCostTracker`` never reach here — they report $0 by design.
    """
    if model in _WARNED_UNKNOWN_MODELS:
        return
    _WARNED_UNKNOWN_MODELS.add(model)
    warnings.warn(
        f"No pricing entry for model {model!r}; reporting $0.00 cost. "
        f"Add it to MODEL_PRICING in querypilot.evals.cost for an accurate estimate.",
        stacklevel=3,
    )


def estimate_usd(model: str | None, prompt_tokens: int, completion_tokens: int) -> float | None:
    if model is None:
        return None
    pricing = _resolve_pricing(model)
    if pricing is None:
        _warn_unknown_model(model)
        return 0.0
    input_per_1k, output_per_1k = pricing
    return round(
        (prompt_tokens / 1000.0) * input_per_1k
        + (completion_tokens / 1000.0) * output_per_1k,
        6,
    )


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
