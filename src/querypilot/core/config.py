from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from querypilot.access import AccessPolicy
from querypilot.access.identity import AttributeValue
from querypilot.core.safety_defaults import DEFAULT_BLOCKED_FUNCTIONS
from querypilot.core.units import parse_bytes

# BigQuery on-demand list price per TiB scanned (US multi-region).
BIGQUERY_PRICE_PER_TIB = 6.25
_WAREHOUSE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


class SafetyPolicy(BaseModel):
    allow_select_star: bool = True
    reject_cartesian_joins: bool = True
    reject_multi_statement: bool = True
    warn_on_select_star: bool = True
    blocked_functions: list[str] = Field(
        default_factory=lambda: sorted(DEFAULT_BLOCKED_FUNCTIONS)
    )
    allowed_functions: list[str] | None = None


class CostGuardSettings(BaseModel):
    """Warehouse cost guards (querypilot.yaml ``cost_guard:``).

    A row cap limits what comes back, not what gets scanned. With a cap set,
    each query is estimated before it runs (BigQuery dry run; Snowflake,
    Databricks, Redshift and Trino EXPLAIN) and rejected above the cap, with
    feedback the model can act on. BigQuery jobs also carry
    ``maximum_bytes_billed``, so the warehouse enforces the byte cap itself.
    """

    model_config = ConfigDict(extra="forbid")

    # Bytes a query may scan: an int or a size such as "5 GB" (BigQuery, Snowflake,
    # Databricks, Trino).
    max_bytes_scanned: int | None = Field(default=None, ge=1)
    # Snowflake micro-partitions a query may read.
    max_partitions_scanned: int | None = Field(default=None, ge=1)
    # Planner cost ceiling in the engine's own units (Redshift EXPLAIN's top cost).
    max_explain_cost: float | None = Field(default=None, gt=0)
    # USD per TiB scanned, for BigQuery on-demand pricing.
    price_per_tib: float = Field(default=BIGQUERY_PRICE_PER_TIB, ge=0)
    # Time-billed warehouses (Snowflake, Databricks SQL, Redshift, Trino): cost is
    # run time x credits per hour x price per credit, when both are set.
    credits_per_hour: float | None = Field(default=None, ge=0)
    price_per_credit: float | None = Field(default=None, ge=0)
    # Snowflake warehouse every query runs on (USE WAREHOUSE): a dedicated small
    # one per agent keeps its spend apart and bounded.
    warehouse: str | None = None
    # What happens when the warehouse can't estimate a query (EXPLAIN or the dry run
    # fails): "deny" refuses it with the reason as repair feedback; "allow" runs it
    # unguarded (BigQuery's maximum_bytes_billed still applies there).
    on_estimate_error: Literal["deny", "allow"] = "deny"

    @field_validator("max_bytes_scanned", mode="before")
    @classmethod
    def _parse_size(cls, value):
        return None if value is None else parse_bytes(value)

    @field_validator("warehouse")
    @classmethod
    def _check_warehouse(cls, value: str | None) -> str | None:
        if value is not None and not _WAREHOUSE_NAME.fullmatch(value):
            raise ValueError(f"warehouse must be a plain identifier (letters, digits, _ and $): {value!r}")
        return value

    @property
    def caps(self) -> bool:
        """True when any cap is set, so queries are estimated before they run."""
        return any(
            cap is not None
            for cap in (self.max_bytes_scanned, self.max_partitions_scanned, self.max_explain_cost)
        )


class QueryPilotConfig(BaseModel):
    dialect: str = "sqlite"
    readonly: bool = True
    max_rows: int = Field(default=100, ge=1)
    timeout_seconds: int = Field(default=10, ge=1)
    max_generation_attempts: int = Field(default=3, ge=1)
    allowed_tables: list[str] | None = None
    blocked_tables: list[str] | None = None
    # Database schemas (namespaces) to introspect; None means the connection's default.
    schemas: list[str] | None = None
    # Business rules and glossary entries passed to the model with the schema,
    # e.g. "Revenue means SUM(amount_cents) / 100 over paid invoices".
    hints: list[str] = Field(default_factory=list)
    # Descriptions keyed by "table" or "table.column"; they override database comments.
    descriptions: dict[str, str] = Field(default_factory=dict)
    # Distinct values sampled per text column for the prompt; 0 disables sampling.
    sample_values: int = Field(default=0, ge=0)
    # Above roughly this many prompt tokens of schema, only relevant tables are sent.
    schema_token_budget: int = Field(default=6000, ge=0)
    # Result-shape checks (all-NULL columns, duplicate rows, join fan-out): a flagged
    # result gets one review and escalates a cascade on the shape trigger.
    result_checks: bool = True
    # A query that names a table or column the cached schema lacks re-reads the
    # schema and is validated again, when the cache is older than this many
    # seconds. 0 turns it off.
    schema_refresh_after_seconds: float = Field(default=60.0, ge=0)
    safety_policy: SafetyPolicy = Field(default_factory=SafetyPolicy)
    access_policy: AccessPolicy = Field(default_factory=AccessPolicy)
    cost_guard: CostGuardSettings = Field(default_factory=CostGuardSettings)
    # Set per caller (``IdentityRegistry.scoped_config``): the access_policies
    # rule in force, the caller's attributes for ``:user.<name>`` in row
    # filters, and whether every table is denied (no rule matched the caller).
    policy_name: str | None = None
    identity_attributes: dict[str, AttributeValue] = Field(default_factory=dict)
    deny_all: bool = False
