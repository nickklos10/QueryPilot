from __future__ import annotations

from pydantic import BaseModel, Field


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
    comment: str | None = None
    comment_is_trusted: bool = Field(default=False, exclude=True)
    foreign_keys: list[ForeignKey] = Field(default_factory=list)
    is_view: bool = False

    @property
    def qualified_name(self) -> str:
        return f"{self.schema_name}.{self.name}" if self.schema_name else self.name

    def get_column(self, name: str) -> ColumnSchema | None:
        lowered = name.lower()
        return next((column for column in self.columns if column.name.lower() == lowered), None)


class QueryExample(BaseModel):
    """A question with SQL a person approved for it, shown to the model as a few-shot example."""

    question: str
    sql: str


class DatabaseSchema(BaseModel):
    dialect: str
    tables: list[TableSchema] = Field(default_factory=list)
    default_schema: str | None = Field(default=None, exclude=True)
    # Business rules and glossary entries for the model (from QueryPilotConfig.hints).
    hints: list[str] = Field(default_factory=list)
    # Verified questions similar to the one being asked (QueryPilot.schema_for_prompt
    # with verified_examples > 0). Prompt-only: left out of serialized schemas.
    examples: list[QueryExample] = Field(default_factory=list, exclude=True)

    def get_table(self, name: str) -> TableSchema | None:
        parts = [part.strip('"').lower() for part in name.split(".")]
        if len(parts) > 2:
            return None
        matches = [table for table in self.tables if table.name.lower() == parts[-1]]
        if len(parts) == 2:
            matches = [
                table for table in matches
                if (self.namespace(table) or "").lower() == parts[0]
            ]
        return matches[0] if len(matches) == 1 else None

    def namespace(self, table: TableSchema) -> str | None:
        return table.schema_name or self.default_schema or ("main" if self.dialect == "sqlite" else None)

    def policy_keys(self, table: TableSchema, *, allow: bool = False) -> set[str]:
        namespace = self.namespace(table)
        keys = {f"{namespace}.{table.name}".lower()} if namespace else set()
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
        return self.get_table(name)

    @property
    def table_names(self) -> set[str]:
        return {table.qualified_name.lower() for table in self.tables}


class SchemaMatch(BaseModel):
    table: str
    column: str | None = None
    score: int
    reason: str


class GeneratedSQL(BaseModel):
    question: str
    sql: str | None
    explanation: str | None = None
    errors: list[str] = Field(default_factory=list)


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
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class QueryResult(BaseModel):
    audit_id: str | None = None
    sql: str
    rows: list[dict] = Field(default_factory=list)
    row_count: int
    execution_time_ms: int
    access_policy: dict = Field(default_factory=dict)


class QueryPilotAnswer(BaseModel):
    audit_id: str | None = None
    question: str
    # The executed SQL (after the validator's rewrite: row limit, row filters).
    sql: str
    # The SQL as the generator wrote it.
    generated_sql: str | None = None
    rows: list[dict] = Field(default_factory=list)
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
