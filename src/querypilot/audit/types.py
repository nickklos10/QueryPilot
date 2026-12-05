from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel, Field

from querypilot.core.types import ValidationResult, VoteSummary


class AuditMetadata(BaseModel):
    actor: str | None = None
    session_id: str | None = None
    app_name: str | None = None
    trace_id: str | None = None


class QueryAuditRecord(BaseModel):
    audit_id: str = Field(default_factory=lambda: str(uuid4()))
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    operation: str
    question: str | None = None
    sql: str | None = None
    rewritten_sql: str | None = None
    validation: ValidationResult | None = None
    valid: bool | None = None
    executed: bool = False
    row_count: int | None = None
    execution_time_ms: int | None = None
    error: str | None = None
    access_policy: dict = Field(default_factory=dict)
    # The caller: the resolved identity when the client acts for one (``as_user``,
    # a bearer token, the proxy's Postgres user), else what the request said.
    actor: str | None = None
    session_id: str | None = None
    app_name: str | None = None
    trace_id: str | None = None
    # The access_policies rule the call ran under ("deny" when none matched the caller).
    policy: str | None = None
    # Set for agent tool calls captured by `querypilot trace` and the Claude Code hooks.
    tool_name: str | None = None
    tool_call_id: str | None = None
    # Tool-call context: sequence, failure class, result size, guard decision.
    details: dict = Field(default_factory=dict)
    # Model cascade: the tier that made the call (generate_sql) or produced the
    # answer (ask), and for ask whether and why it escalated. None for a plain generator.
    tier: str | None = None
    escalated: bool | None = None
    escalation_reason: str | None = None
    # The verified query served (ask) or turned down (verified_query) for the question.
    verified_id: int | None = None
    # The named metric the SQL was compiled from (ask), if any.
    metric: str | None = None
    # The multi-sample vote held for the question (ask), if any.
    vote: VoteSummary | None = None
    # Warehouse cost guards: bytes the query scanned (or would have, when the
    # cost guard rejected it) and its estimated warehouse cost in USD.
    bytes_scanned: int | None = None
    warehouse_cost_usd: float | None = None

    @classmethod
    def create(
        cls,
        *,
        operation: str,
        metadata: AuditMetadata | None = None,
        **kwargs,
    ) -> QueryAuditRecord:
        metadata = metadata or AuditMetadata()
        return cls(
            operation=operation,
            actor=metadata.actor,
            session_id=metadata.session_id,
            app_name=metadata.app_name,
            trace_id=metadata.trace_id,
            **kwargs,
        )
