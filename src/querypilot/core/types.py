from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ColumnSchema(BaseModel):
    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    comment: str | None = None
    comment_is_trusted: bool = Field(default=False, exclude=True)
    # A few distinct stored values, shown to the model so it filters on real literals.
    sample_values: list[str] = Field(default_factory=list)
    # True when sample_values lists every value the column holds (a small enum).
    sample_values_complete: bool = False


class ForeignKey(BaseModel):
    columns: list[str]
    referred_table: str
    referred_columns: list[str]


class TableSchema(BaseModel):
    name: str
    columns: list[ColumnSchema] = Field(default_factory=list)
    schema_name: str | None = None
    # The table's catalog when it is not the connection's own: a BigQuery project,
    # Snowflake database, or Databricks / Trino catalog (``schemas: [project.dataset]``).
    catalog: str | None = None
    comment: str | None = None
    comment_is_trusted: bool = Field(default=False, exclude=True)
    foreign_keys: list[ForeignKey] = Field(default_factory=list)
    is_view: bool = False

    @property
    def qualified_name(self) -> str:
        return ".".join(part for part in (self.catalog, self.schema_name, self.name) if part)

    def get_column(self, name: str) -> ColumnSchema | None:
        lowered = name.lower()
        return next((column for column in self.columns if column.name.lower() == lowered), None)


METRIC_FILTER_OPS = ("=", "!=", ">", ">=", "<", "<=", "in", "not in", "between", "is null", "is not null")


class MetricDefinition(BaseModel):
    """A named metric from the ``metrics:`` section of querypilot.yaml.

    ``sql`` is the aggregate expression (``SUM(invoices.amount_cents) / 100.0``)
    and ``table`` the table it aggregates; ``filters`` always apply. Columns are
    written ``table.column`` in the database's dialect. ``dimensions`` are the
    columns a query may group or filter by; the compiler joins their tables by
    following foreign keys from ``table``.
    """

    model_config = ConfigDict(extra="forbid")

    description: str = ""
    sql: str
    table: str
    filters: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    time_dimension: str | None = None


class NamedMetric(MetricDefinition):
    name: str


class MetricFilter(BaseModel):
    dimension: str
    op: str = "="
    values: list[str | int | float] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _single_value(cls, data: Any) -> Any:
        if isinstance(data, dict) and "value" in data and "values" not in data:
            data = {**data, "values": [data["value"]]}
            data.pop("value")
        return data


class MetricRequest(BaseModel):
    """A query of a named metric: what the model returns instead of SQL when a metric fits."""

    name: str
    dimensions: list[str] = Field(default_factory=list)
    filters: list[MetricFilter] = Field(default_factory=list)
    # day, week, month, quarter or year; groups by the metric's time dimension.
    time_grain: str | None = None
    limit: int | None = Field(default=None, ge=1)


class QueryExample(BaseModel):
    """A question with SQL a person approved for it, shown to the model as a few-shot example."""

    question: str
    sql: str


class DatabaseSchema(BaseModel):
    dialect: str
    tables: list[TableSchema] = Field(default_factory=list)
    default_schema: str | None = Field(default=None, exclude=True)
    # The connection's own catalog (BigQuery project, Snowflake database, Databricks
    # or Trino catalog), so ``catalog.schema.table`` names resolve.
    default_catalog: str | None = Field(default=None, exclude=True)
    # Business rules and glossary entries for the model (from QueryPilotConfig.hints).
    hints: list[str] = Field(default_factory=list)
    # Verified questions similar to the one being asked (QueryPilot.schema_for_prompt
    # with verified_examples > 0). Prompt-only: left out of serialized schemas.
    examples: list[QueryExample] = Field(default_factory=list, exclude=True)
    # Named metrics the caller may query (QueryPilot.schema_for_prompt). Prompt-only.
    metrics: list[NamedMetric] = Field(default_factory=list, exclude=True)

    def get_table(self, name: str) -> TableSchema | None:
        """The table ``name`` refers to: ``table``, ``schema.table`` or ``catalog.schema.table``.

        A name without a catalog means the connection's own catalog, so it never
        matches a table from another catalog (``schemas: [other_project.dataset]``).
        """
        parts = [part.strip('"`').lower() for part in name.split(".")]
        if len(parts) > 3:
            return None
        matches = [table for table in self.tables if table.name.lower() == parts[-1]]
        if len(parts) >= 2:
            matches = [
                table for table in matches
                if (self.namespace(table) or "").lower() == parts[-2]
            ]
        if len(parts) == 3:
            matches = [table for table in matches if (self.catalog_of(table) or "").lower() == parts[0]]
        else:
            matches = [table for table in matches if not self.is_foreign(table)]
        return matches[0] if len(matches) == 1 else None

    def namespace(self, table: TableSchema) -> str | None:
        return table.schema_name or self.default_schema or ("main" if self.dialect == "sqlite" else None)

    def catalog_of(self, table: TableSchema) -> str | None:
        return table.catalog or self.default_catalog

    def is_foreign(self, table: TableSchema) -> bool:
        """True for a table in another catalog than the connection's own."""
        return bool(table.catalog) and (table.catalog or "").lower() != (self.default_catalog or "").lower()

    def policy_keys(self, table: TableSchema, *, allow: bool = False) -> set[str]:
        namespace = self.namespace(table)
        catalog = self.catalog_of(table)
        keys: set[str] = set()
        if catalog and namespace:
            keys.add(f"{catalog}.{namespace}.{table.name}".lower())
        # An allowlist entry without a catalog names the connection's own catalog,
        # so it cannot grant a table from another one.
        if namespace and not (allow and self.is_foreign(table)):
            keys.add(f"{namespace}.{table.name}".lower())
        # Broad denials and other restrictions apply across schemas. A bare
        # allowlist entry cannot grant access to two separate relations.
        if not allow or self.get_table(table.name) is not None:
            keys.add(table.name.lower())
        return keys

    def foreign_key_target(self, table: TableSchema, key: ForeignKey) -> TableSchema | None:
        namespace = self.namespace(table)
        name = key.referred_table
        if namespace and "." not in name:
            name = f"{namespace}.{name}"
        if self.is_foreign(table) and name.count(".") == 1:
            name = f"{table.catalog}.{name}"
        return self.get_table(name)

    @property
    def table_names(self) -> set[str]:
        return {table.qualified_name.lower() for table in self.tables}


class SchemaMatch(BaseModel):
    table: str
    column: str | None = None
    score: int
    reason: str


class VoteSummary(BaseModel):
    """A multi-sample vote (``generation.voting``) held after the cascade's first tier failed."""

    # Candidates drawn, candidates whose result counted, and the largest group
    # that agreed on one result.
    samples: int
    valid: int
    agreeing: int
    # True when the largest group was a majority and its answer was used.
    selected: bool


class GeneratedSQL(BaseModel):
    question: str
    sql: str | None
    explanation: str | None = None
    errors: list[str] = Field(default_factory=list)
    # Set instead of ``sql`` when the model chose a named metric; QueryPilot compiles it.
    metric: MetricRequest | None = None


class PolicyCheck(BaseModel):
    name: str
    passed: bool
    message: str
    severity: str = "low"


class ValidationResult(BaseModel):
    audit_id: str | None = None
    valid: bool
    readonly: bool
    tables: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    limit_applied: bool = False
    rewritten_sql: str | None = None
    risk_level: str = "low"
    blocked_reason: str | None = None
    policy_checks: list[PolicyCheck] = Field(default_factory=list)
    query_fingerprint: str | None = None
    access_policy: dict = Field(default_factory=dict)
    # Masking mode for each output column, by position (None means unmasked).
    output_masks: list[str | None] = Field(default_factory=list)
    # Bind parameters of ``rewritten_sql`` (identity attributes from row filters).
    parameters: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    # What actually runs when the row cap was applied: ``rewritten_sql`` with one row
    # more than the cap, so a result that reaches the cap is known to be cut, not
    # guessed. Not part of the public result.
    fetch_sql: str | None = Field(default=None, exclude=True, repr=False)
    # True when the cached schema lacked a name in the query and was re-read before deciding.
    schema_refreshed: bool = False


class ScanEstimate(BaseModel):
    """What the warehouse says a query will scan, before it runs (dry run or EXPLAIN).

    Each field is None where the engine does not report it.
    """

    engine: str
    bytes_scanned: int | None = None
    # Snowflake micro-partitions the query would read, of how many in its tables.
    partitions_scanned: int | None = None
    partitions_total: int | None = None
    # Planner cost in the engine's own units (Redshift EXPLAIN).
    explain_cost: float | None = None
    # Largest scans first: table -> bytes (or partitions, for Snowflake) it would read.
    tables: dict[str, int | None] = Field(default_factory=dict)
    # Columns that prune the scan, by table: partitioning first, then clustering.
    partition_columns: dict[str, list[str]] = Field(default_factory=dict)


class ResultSource(BaseModel):
    """Where a result came from: the database, the tables read and the schema checked against.

    Hosts, users, passwords and URL options are left out: this goes to agents.
    """

    engine: str | None = None
    # The database (catalog, or a SQLite file's name) the query ran in, when the URL names one.
    database: str | None = None
    dialect: str
    tables: list[str] = Field(default_factory=list)
    # When the schema the query was validated against was read from the database.
    schema_loaded_at: datetime | None = None
    # True when the cached schema lacked a name in the query and was re-read first.
    schema_refreshed: bool = False


class QueryResult(BaseModel):
    audit_id: str | None = None
    sql: str
    rows: list[dict] = Field(default_factory=list)
    row_count: int
    # True when the row cap cut the result: more rows matched than were returned.
    truncated: bool = False
    execution_time_ms: int
    access_policy: dict = Field(default_factory=dict)
    # Warehouse cost guards (``cost_guard``): bytes the query scanned (billed bytes
    # where the warehouse reports them, else the pre-run estimate) and its
    # estimated warehouse cost in USD. None where unknown.
    bytes_scanned: int | None = None
    warehouse_cost_usd: float | None = None
    scan: ScanEstimate | None = None
    source: ResultSource | None = None


class QueryPilotAnswer(BaseModel):
    audit_id: str | None = None
    question: str
    # The executed SQL (after the validator's rewrite: row limit, row filters).
    sql: str
    # The SQL as the generator wrote it.
    generated_sql: str | None = None
    rows: list[dict] = Field(default_factory=list)
    # True when the row cap cut the result: more rows matched than were returned.
    truncated: bool = False
    explanation: str
    validation: ValidationResult
    execution_time_ms: int
    access_policy: dict = Field(default_factory=dict)
    # Model cascade (CascadeSQLGenerator): the tier that produced the answer,
    # whether the question was escalated past the first tier, and why. None
    # and False for a plain generator.
    tier: str | None = None
    escalated: bool = False
    escalation_reason: str | None = None
    # The verified query that answered the question without a model call, if any.
    verified_id: int | None = None
    # The named metric that answered the question (compiled to ``sql``), if any.
    metric: str | None = None
    # The multi-sample vote held after the cascade's first tier failed, if any.
    vote: VoteSummary | None = None
    # Bytes the query scanned and its estimated warehouse cost (``cost_guard``), if known.
    bytes_scanned: int | None = None
    warehouse_cost_usd: float | None = None
    source: ResultSource | None = None
