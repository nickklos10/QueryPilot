"""Project config file (``querypilot.yaml``) shared by the CLI, servers and library."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from querypilot.access import (
    AccessPolicy,
    IdentityRegistry,
    IdentitySettings,
    PolicyRule,
)
from querypilot.core.config import CostGuardSettings
from querypilot.core.types import MetricDefinition

CONFIG_FILENAMES = ("querypilot.yaml", "querypilot.yml", "querypilot.json")

_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class CascadeTierSettings(BaseModel):
    provider: str
    model: str | None = None
    base_url: str | None = None
    effort: str | None = None
    thinking: str | None = None
    max_attempts: int = Field(default=2, ge=1)
    # Label in answers, audit records and reports (default: provider:model).
    name: str | None = None


class VotingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    samples: int = Field(default=3, ge=2, le=9)
    # Applied by generators whose model accepts it (OpenAI-compatible endpoints,
    # pre-GPT-5 OpenAI models); null keeps every model's default sampling.
    temperature: float | None = Field(default=0.7, ge=0, le=2)


class GeneratorSettings(BaseModel):
    # auto picks openai or anthropic from the API keys in the environment, else demo.
    provider: str = "auto"
    model: str | None = None
    base_url: str | None = None
    # Anthropic only: output_config.effort (low .. max) and thinking
    # (default | adaptive | off). None keeps the model's own defaults.
    effort: str | None = None
    thinking: str | None = None
    # Model cascade, cheapest tier first: each tier gets max_attempts tries and
    # the next is called only when a tier fails on an escalate_on trigger
    # (no_sql, validation, execution, empty, shape; default: all). When set, the
    # single-generator fields above are ignored.
    cascade: list[CascadeTierSettings] | None = None
    escalate_on: list[str] | None = None
    # Cascade only: before escalating past the first tier, draw this many fresh
    # samples from it and use the result a majority agrees on (off by default).
    voting: VotingConfig | None = None


class VerifiedSettings(BaseModel):
    # SQLite file of approved question/SQL pairs (`querypilot verified add/import/approve`).
    # Unset: no verified cache.
    path: str | None = None
    # Similar approved pairs added to the prompt as few-shot examples (0: off).
    examples: int = Field(default=0, ge=0, le=10)


class ProjectConfig(BaseModel):
    database_url: str | None = None
    dialect: str | None = None
    max_rows: int = Field(default=100, ge=1)
    timeout_seconds: int = Field(default=10, ge=1)
    allowed_tables: list[str] | None = None
    blocked_tables: list[str] | None = None
    schemas: list[str] | None = None
    hints: list[str] = Field(default_factory=list)
    descriptions: dict[str, str] = Field(default_factory=dict)
    sample_values: int = Field(default=0, ge=0)
    schema_token_budget: int = Field(default=6000, ge=0)
    # Result-shape checks (all-NULL columns, duplicate rows, join fan-out).
    result_checks: bool = True
    # Re-read a schema older than this before rejecting an unknown table or column; 0: off.
    schema_refresh_after_seconds: float = Field(default=60.0, ge=0)
    access_policy: AccessPolicy | None = None
    generator: GeneratorSettings = Field(default_factory=GeneratorSettings)
    verified: VerifiedSettings = Field(default_factory=VerifiedSettings)
    # Named metrics the model can choose instead of writing SQL (see README "Metrics layer").
    metrics: dict[str, MetricDefinition] = Field(default_factory=dict)
    # Per-user identity (see README "Per-user identity"): known callers, and the
    # rules mapping them or their groups to policies. With access_policies set,
    # a caller no rule matches can read nothing.
    identities: dict[str, IdentitySettings] = Field(default_factory=dict)
    access_policies: list[PolicyRule] = Field(default_factory=list)
    # Warehouse cost guards (see README "Warehouse cost guards"): scan caps checked
    # before each query runs, a Snowflake warehouse, and prices for the cost report.
    cost_guard: CostGuardSettings | None = None

    def identity_registry(self) -> IdentityRegistry | None:
        if not self.identities and not self.access_policies:
            return None
        return IdentityRegistry(self.identities, self.access_policies)


def find_config(start: str | Path | None = None) -> Path | None:
    """Return the first querypilot config file in ``start`` (default: the current directory)."""
    directory = Path(start) if start is not None else Path.cwd()
    for name in CONFIG_FILENAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def load_project_config(path: str | Path) -> ProjectConfig:
    """Load a project config; ``${VAR}`` references are expanded from the environment."""
    config_path = Path(path)
    text = config_path.read_text()
    if config_path.suffix == ".json":
        payload = json.loads(text)
    else:
        try:
            import yaml
        except ImportError as exc:
            raise ImportError('Install PyYAML (pip install "querypilot[eval]") to read YAML config.') from exc
        payload = yaml.safe_load(text)
    config = ProjectConfig.model_validate(_expand_env(payload or {}))
    # Blank entries are placeholders from `querypilot init`, not real descriptions.
    config.descriptions = {key: value for key, value in config.descriptions.items() if value and value.strip()}
    return config


def resolve_generator_name(provider: str | None) -> str:
    """Map "auto" (or nothing) to a concrete generator based on the environment."""
    name = (provider or os.getenv("QUERYPILOT_GENERATOR") or "auto").lower()
    if name != "auto":
        return name
    if os.getenv("OPENAI_API_KEY"):
        return "openai"
    if os.getenv("ANTHROPIC_API_KEY"):
        return "anthropic"
    return "demo"


def build_generator(settings: GeneratorSettings) -> Any:
    from querypilot.evals.factory import build_cascade
    from querypilot.evals.factory import build_generator as build_named_generator

    if settings.cascade:
        return build_cascade(
            [tier.model_dump() for tier in settings.cascade],
            escalate_on=settings.escalate_on,
            base_url=settings.base_url,
            voting=settings.voting.model_dump() if settings.voting else None,
        )
    if settings.escalate_on is not None:
        raise ValueError("generator.escalate_on applies only with generator.cascade.")
    if settings.voting is not None:
        raise ValueError("generator.voting applies only with generator.cascade.")
    name = resolve_generator_name(settings.provider)
    return build_named_generator(
        name,
        model=settings.model,
        base_url=settings.base_url,
        effort=settings.effort,
        thinking=settings.thinking,
    )


def connect_project(config: ProjectConfig, **overrides: Any):
    """Build a QueryPilot client from a ProjectConfig; keyword overrides win."""
    from querypilot.core.client import QueryPilot

    kwargs: dict[str, Any] = {
        "database_url": config.database_url,
        "dialect": config.dialect,
        "max_rows": config.max_rows,
        "timeout_seconds": config.timeout_seconds,
        "allowed_tables": config.allowed_tables,
        "blocked_tables": config.blocked_tables,
        "access_policy": config.access_policy,
        "schemas": config.schemas,
        "hints": config.hints,
        "descriptions": config.descriptions,
        "sample_values": config.sample_values,
        "schema_token_budget": config.schema_token_budget,
        "result_checks": config.result_checks,
        "schema_refresh_after_seconds": config.schema_refresh_after_seconds,
        "cost_guard": config.cost_guard,
    }
    kwargs.update({key: value for key, value in overrides.items() if value is not None})
    if not kwargs.get("database_url"):
        raise ValueError("No database URL: set database_url in querypilot.yaml, pass --db, or set QUERYPILOT_DATABASE_URL.")
    if "generator" not in kwargs:
        kwargs["generator"] = build_generator(config.generator)
    if "metrics" not in kwargs and config.metrics:
        kwargs["metrics"] = config.metrics
    if "identities" not in kwargs:
        registry = config.identity_registry()
        if registry is not None:
            kwargs["identities"] = registry
    if "verified" not in kwargs and config.verified.path:
        kwargs["verified"] = config.verified.path
        kwargs.setdefault("verified_examples", config.verified.examples)
    return QueryPilot.connect(**kwargs)


def _expand_env(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in os.environ:
            raise ValueError(f"Environment variable {name} referenced in the QueryPilot config is not set.")
        return os.environ[name]

    return _ENV_REFERENCE.sub(replace, value)
