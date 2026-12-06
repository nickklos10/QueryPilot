from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sqlglot
from sqlalchemy.engine import Engine

from querypilot.access import AccessPolicy, Identity, IdentityRegistry
from querypilot.access.policy import MASK_STRENGTH
from querypilot.adapters.toolkit import QueryPilotToolkit
from querypilot.audit import (
    AuditMetadata,
    AuditSink,
    InMemoryAuditSink,
    QueryAuditRecord,
)
from querypilot.connectors.base import BaseConnector, connection_label
from querypilot.connectors.registry import (
    create_connector,
    dialect_from_url,
    normalize_dialect,
)
from querypilot.core.config import CostGuardSettings, QueryPilotConfig, SafetyPolicy
from querypilot.core.limits import (
    MAX_QUESTION_BYTES,
    GenerationBudget,
    ResultSizeLimitError,
    require_size,
)
from querypilot.core.types import (
    DatabaseSchema,
    GeneratedSQL,
    MetricDefinition,
    MetricRequest,
    NamedMetric,
    QueryExample,
    QueryPilotAnswer,
    QueryResult,
    ResultSource,
    SchemaMatch,
    TableSchema,
    ValidationResult,
    VoteSummary,
)
from querypilot.execution.cost import (
    CostLimitError,
    attach_cost,
    check_scan,
    estimate_scan,
)
from querypilot.execution.errors import UPSTREAM, UpstreamError, classify_error
from querypilot.execution.formatter import explain_result
from querypilot.execution.runner import execute
from querypilot.execution.shape import SHAPE_FEEDBACK, shape_issues
from querypilot.generation.cascade import AttemptPlan, start_attempts
from querypilot.generation.sql_generator import DemoSQLGenerator, SQLGenerator
from querypilot.generation.voting import Candidate, draw_samples, select_majority
from querypilot.metrics.compiler import (
    CompiledMetric,
    MetricError,
    compile_metric,
    metric_tables,
)
from querypilot.schema.enrich import enrich_schema
from querypilot.schema.pruning import prune_schema, visible_schema
from querypilot.schema.sampling import apply_samples, cached_samples, clear_sample_cache
from querypilot.schema.search import search_schema as search_schema_impl
from querypilot.validation.autofix import fix_unknown_column
from querypilot.validation.feedback import (
    clean_db_message,
    clean_error,
    describe_db_error,
    public_errors,
    repair_hints,
)
from querypilot.validation.validator import SQLValidator
from querypilot.verified.store import VerifiedQuery, VerifiedStore

# How much larger the schema context gets when the model cannot answer from a pruned one.
_EXPANDED_BUDGET_FACTOR = 4
# Deterministic column renames per question (each one fixes one misspelled column).
_MAX_DETERMINISTIC_REPAIRS = 3
# How long a voting sample waits for a free generation slot.
_VOTE_SLOT_WAIT_SECONDS = 30.0
# What fail_over did: a vote answered, the next tier took over, or nothing more to try.
_ANSWERED, _ESCALATED, _STOPPED = "answered", "escalated", "stopped"
# generated, validation, result, tier
_Answer = tuple[GeneratedSQL, ValidationResult, QueryResult, str | None]

class SQLValidationError(ValueError):
    """An execution request rejected by the SQL validator."""


class QueryPilot:
    def __init__(
        self,
        connector: BaseConnector,
        config: QueryPilotConfig,
        generator: SQLGenerator | None = None,
        audit_sink: AuditSink | None = None,
        audit_metadata: AuditMetadata | None = None,
        *,
        verified: VerifiedStore | None = None,
        verified_examples: int = 0,
        metrics: Mapping[str, MetricDefinition] | None = None,
        identities: IdentityRegistry | None = None,
        identity: Identity | None = None,
    ) -> None:
        if verified_examples < 0:
            raise ValueError("verified_examples must be 0 or more.")
        self._generation_budget = GenerationBudget()
        connector.cost_guard = config.cost_guard
        self.connector = connector
        # Introspection always uses the shared connection, not a caller's own.
        self._schema_connector = connector
        # The config before any caller's policy; ``as_user`` scopes copies from it.
        self._base_config = config
        # Who is asking (``as_user``) and the registry that maps callers to policies.
        # With access_policies set, a client with no identity gets the deny policy.
        self.identities = identities
        self.identity = identity
        if identities or identity is not None:
            config = (identities or IdentityRegistry()).scoped_config(config, identity)
        self.config = config
        self.generator = generator or DemoSQLGenerator()
        self.validator = SQLValidator(config)
        self.audit_sink = audit_sink or InMemoryAuditSink()
        self.audit_metadata = _resolved_metadata(audit_metadata, identity, resolving=bool(identities))
        # Shared with with_audit_metadata() and as_user() copies (sample values are cached per connector).
        self._schema_cache = _SchemaCache()
        # Connections of callers with their own database_url, by URL; shared with copies.
        self._caller_connectors: dict[str, BaseConnector] = {}
        self._connect_kwargs: dict[str, Any] = {}
        # Approved question/SQL pairs: an exact match is answered without a model
        # call, and the ``verified_examples`` closest ones go into the prompt.
        self.verified = verified
        self.verified_examples = verified_examples
        # Named metrics (querypilot.yaml ``metrics:``): the model may answer with a
        # metric request, which QueryPilot compiles to SQL (metrics.compiler).
        self.metrics: dict[str, MetricDefinition] = dict(metrics or {})

    @classmethod
    def connect(
        cls,
        database_url: str | Engine,
        dialect: str | None = None,
        readonly: bool = True,
        max_rows: int = 100,
        timeout_seconds: int = 10,
        max_generation_attempts: int = 3,
        allowed_tables: list[str] | None = None,
        blocked_tables: list[str] | None = None,
        safety_policy: SafetyPolicy | None = None,
        access_policy: AccessPolicy | None = None,
        generator: SQLGenerator | None = None,
        audit_sink: AuditSink | None = None,
        audit_metadata: AuditMetadata | None = None,
        *,
        schemas: list[str] | None = None,
        hints: list[str] | None = None,
        descriptions: dict[str, str] | None = None,
        sample_values: int = 0,
        schema_token_budget: int = 6000,
        result_checks: bool = True,
        schema_refresh_after_seconds: float = 60.0,
        engine_kwargs: dict[str, Any] | None = None,
        verified: VerifiedStore | str | Path | None = None,
        verified_examples: int = 0,
        metrics: Mapping[str, MetricDefinition | dict[str, Any]] | None = None,
        identities: IdentityRegistry | None = None,
        identity: Identity | str | None = None,
        cost_guard: CostGuardSettings | Mapping[str, Any] | None = None,
    ) -> QueryPilot:
        """Connect to a SQLAlchemy URL or ``Engine``; the SQL dialect is inferred from it unless given.

        Drivers for databases other than SQLite and Postgres come from pip extras,
        e.g. ``pip install "querypilot[duckdb]"``.

        ``verified`` is a ``VerifiedStore`` (or the path of its SQLite file):
        questions that match an approved entry are answered with its SQL, still
        validated and run under the access policy, without a model call.
        ``verified_examples`` adds that many similar approved entries to the
        prompt as few-shot examples (default 0: off).

        ``metrics`` maps metric names to ``MetricDefinition``s (or dicts in the
        querypilot.yaml ``metrics:`` shape); see ``query_metric``.

        ``result_checks`` turns the result-shape checks (``execution.shape``) on
        or off: a result with an all-NULL column, duplicate rows where the
        question asks for one per item, or join fan-out gets one review.

        ``schema_refresh_after_seconds``: a query naming a table or column the
        cached schema lacks re-reads the schema once it is at least this old,
        then is validated again (0: never).

        ``identities`` (an ``IdentityRegistry``) maps callers to access policies;
        ``identity`` is who this client acts for (see ``as_user``).

        ``cost_guard`` (``CostGuardSettings`` or a dict in the querypilot.yaml
        ``cost_guard:`` shape) caps what a query may scan: each query is estimated
        first and rejected above the cap with feedback the model can act on.
        """
        resolved_dialect = normalize_dialect(dialect) if dialect else dialect_from_url(database_url)
        config = QueryPilotConfig(
            dialect=resolved_dialect,
            readonly=readonly,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
            max_generation_attempts=max_generation_attempts,
            allowed_tables=allowed_tables,
            blocked_tables=blocked_tables,
            schemas=schemas,
            hints=hints or [],
            descriptions=descriptions or {},
            sample_values=sample_values,
            schema_token_budget=schema_token_budget,
            result_checks=result_checks,
            schema_refresh_after_seconds=schema_refresh_after_seconds,
            safety_policy=safety_policy or SafetyPolicy(),
            access_policy=access_policy or AccessPolicy(),
            cost_guard=CostGuardSettings.model_validate(cost_guard or {}),
        )
        connector = create_connector(
            database_url,
            resolved_dialect,
            timeout_seconds=timeout_seconds,
            schemas=schemas,
            engine_kwargs=engine_kwargs,
        )
        client = cls(
            connector=connector,
            config=config,
            generator=generator,
            audit_sink=audit_sink,
            audit_metadata=audit_metadata,
            verified=VerifiedStore(verified) if isinstance(verified, str | Path) else verified,
            verified_examples=verified_examples,
            metrics={
                name: MetricDefinition.model_validate(definition)
                for name, definition in (metrics or {}).items()
            },
            identities=identities,
        )
        client._connect_kwargs = {"schemas": schemas, "engine_kwargs": engine_kwargs}
        return client.as_user(identity) if identity is not None else client

    @classmethod
    def from_config(cls, path: str | Path | None = None, **overrides: Any) -> QueryPilot:
        """Connect using a querypilot.yaml project config (default: ./querypilot.yaml).

        Keyword overrides take precedence over the file, e.g. ``generator=`` or ``max_rows=``.
        """
        from querypilot.project import connect_project, find_config, load_project_config

        config_path = Path(path) if path is not None else find_config()
        if config_path is None:
            raise FileNotFoundError("No querypilot.yaml found; run `querypilot init` to create one.")
        return connect_project(load_project_config(config_path), **overrides)

    def get_schema(self) -> DatabaseSchema:
        """Return the introspected schema, cached after the first call.

        The cache is shared with every ``with_audit_metadata`` copy of this
        client, and concurrent first calls introspect only once.
        """
        cache = self._schema_cache
        schema = cache.schema
        if schema is None:
            with cache.lock:
                if cache.schema is None:
                    cache.schema = enrich_schema(
                        self._schema_connector.get_schema(), self._base_config
                    )
                    cache.loaded_at = datetime.now(UTC)
                schema = cache.schema
        return schema

    def refresh_schema(self) -> DatabaseSchema:
        """Drop the cached schema and sample values (for this client and its copies) and
        introspect the database again."""
        with self._schema_cache.lock:
            self._schema_cache.schema = None
            self._schema_cache.row_counts.clear()
        clear_sample_cache(self.connector)
        return self.get_schema()

    def visible_schema(self) -> DatabaseSchema:
        """The schema without the tables, columns and foreign keys the access policy hides.

        This is what agents may see; ``get_schema`` is the full, unfiltered schema.
        """
        return visible_schema(self.get_schema(), self.config)

    def table_details(self, table_names: list[str]) -> list[TableSchema]:
        """Return full table definitions (keys, comments, sample values) for the named tables.

        Tables and columns hidden by the access policy are left out, and sample
        values are only fetched for columns the policy lets the caller read
        unmasked and unfiltered. The results are copies.
        """
        schema = self.visible_schema()
        tables = [schema.get_table(name) for name in table_names]
        return [self._with_samples(table) for table in tables if table is not None]

    def schema_for_prompt(self, question: str, *, token_budget: int | None = None) -> DatabaseSchema:
        """Return the schema context sent to the generator for this question.

        The access-policy-visible schema, pruned to the tables relevant to the
        question only when it exceeds ``schema_token_budget`` (keeping
        foreign-key bridge tables), with sample values and ``config.hints``.
        """
        visible = self.visible_schema()
        for table in visible.tables:
            if not table.comment_is_trusted:
                table.comment = None
            for column in table.columns:
                if not column.comment_is_trusted:
                    column.comment = None
        pruned = prune_schema(
            visible,
            question,
            self.config.schema_token_budget if token_budget is None else token_budget,
            sample_values=self.config.sample_values,
        )
        return pruned.model_copy(
            update={
                "tables": [self._with_samples(table) for table in pruned.tables],
                "hints": list(self.config.hints),
                "examples": self.verified_examples_for(question),
                "metrics": self.visible_metrics(),
            }
        )

    def visible_metrics(self) -> list[NamedMetric]:
        """The configured metrics whose tables are all visible to the caller."""
        if not self.metrics:
            return []
        visible = self.visible_schema()
        return [
            NamedMetric(name=name, **definition.model_dump())
            for name, definition in self.metrics.items()
            if all(visible.get_table(table) is not None for table in metric_tables(definition))
        ]

    def compile_metric(self, request: MetricRequest | dict[str, Any]) -> CompiledMetric:
        """The SQL for a metric request; raises ``MetricError`` saying what to change.

        Only metrics and tables visible to the caller are used. The SQL is not run
        or validated here: ``query_metric`` (and ``ask``) validate it like any query.
        """
        parsed = request if isinstance(request, MetricRequest) else MetricRequest.model_validate(request)
        metrics = {metric.name: MetricDefinition(**metric.model_dump(exclude={"name"})) for metric in self.visible_metrics()}
        return compile_metric(parsed, metrics, self.visible_schema(), max_rows=self.config.max_rows)

    def query_metric(self, request: MetricRequest | dict[str, Any]) -> QueryResult:
        """Compile a metric request and run it through ``execute_sql`` (validation, access policy)."""
        return self.execute_sql(self.compile_metric(request).sql)

    def verified_examples_for(self, question: str, k: int | None = None) -> list[QueryExample]:
        """Up to ``k`` (default ``verified_examples``) approved entries closest to ``question``.

        Stale entries count (an example still shows how the question was
        answered); entries that read a table the access policy hides do not.
        """
        limit = self.verified_examples if k is None else k
        if self.verified is None or limit <= 0:
            return []
        visible = self.visible_schema()
        return [
            QueryExample(question=entry.question, sql=entry.sql)
            for entry, _ in self.verified.similar(question, limit, policy=self.config.policy_name)
            if entry.readable_in(visible)
        ]

    def find_verified(self, question: str) -> VerifiedQuery | None:
        """The approved entry that answers ``question`` directly: same normalized question,
        no table changed since approval, and every table visible to the caller."""
        if self.verified is None:
            return None
        schema = self.get_schema()
        visible = self.visible_schema()
        for entry in self.verified.exact(question, policy=self.config.policy_name):
            if not entry.is_stale(schema) and entry.readable_in(visible):
                return entry
        return None

    def _with_samples(self, table: TableSchema) -> TableSchema:
        if self.config.sample_values <= 0:
            return table.model_copy(deep=True)
        samples = cached_samples(self.connector, table, self.config.dialect, self.config, self.get_schema())
        return apply_samples(table, samples, limit=self.config.sample_values)

    def search_schema(self, query: str) -> list[SchemaMatch]:
        """Tables (and their matching columns) relevant to ``query``, within the visible schema."""
        require_size(query, MAX_QUESTION_BYTES, "Schema search")
        matches = search_schema_impl(self.visible_schema(), query)
        self._write_audit_record(
            operation="schema_search",
            question=query,
            row_count=len(matches),
            executed=True,
        )
        return matches

    def generate_sql(self, question: str, schema: DatabaseSchema | None = None) -> GeneratedSQL:
        """Generate SQL for ``question`` from the prompt schema (see ``schema_for_prompt``)."""
        require_size(question, MAX_QUESTION_BYTES, "Question")
        context = schema if schema is not None else self.schema_for_prompt(question)
        with self._generation_budget.reserve():
            generated = self.generator.generate(question, context, self.config.max_rows)
        self._write_audit_record(
            operation="generate_sql",
            question=question,
            sql=generated.sql,
            error="; ".join(generated.errors) if generated.errors else None,
            executed=generated.sql is not None,
        )
        return generated

    def _validate(self, sql: str) -> ValidationResult:
        """Validate ``sql``; re-read a stale schema first when it lacks a name in the query.

        A table or column added since the schema was read would otherwise be
        rejected until someone calls ``refresh_schema``. Only a rejection made
        of unknown names triggers it, and only when the cached schema is older
        than ``schema_refresh_after_seconds``, so a misspelling costs at most one
        re-read per window.
        """
        validation = self.validator.validate(sql, self.get_schema())
        if validation.valid or not _only_unknown_names(validation.errors):
            return validation
        after = self.config.schema_refresh_after_seconds
        loaded = self._schema_cache.loaded_at
        if not after or loaded is None or (datetime.now(UTC) - loaded).total_seconds() < after:
            return validation
        cache = self._schema_cache
        try:
            # Read first, then swap: a failed read keeps the cached schema.
            schema = enrich_schema(self._schema_connector.get_schema(), self._base_config)
        except Exception:  # noqa: BLE001 - keep the first decision if the database can't be read
            with cache.lock:
                cache.loaded_at = datetime.now(UTC)  # and wait a window before trying again
            return validation
        with cache.lock:
            cache.schema, cache.loaded_at = schema, datetime.now(UTC)
            cache.row_counts.clear()
        clear_sample_cache(self.connector)
        retried = self.validator.validate(sql, schema)
        retried.schema_refreshed = True
        return retried

    def _source(self, validation: ValidationResult) -> ResultSource:
        """Where a result comes from: the connection that ran it, its tables, the schema's age."""
        engine, database = connection_label(getattr(self.connector, "database_url", None))
        return ResultSource(
            engine=engine or getattr(self.connector, "backend", None),
            database=database,
            dialect=self.config.dialect,
            tables=list(validation.tables),
            schema_loaded_at=self._schema_cache.loaded_at,
            schema_refreshed=validation.schema_refreshed,
        )

    def validate_sql(self, sql: str) -> ValidationResult:
        validation = self._validate(sql)
        record = self._write_audit_record(
            operation="validate_sql",
            sql=sql,
            rewritten_sql=validation.rewritten_sql,
                validation=validation,
                valid=validation.valid,
                access_policy=validation.access_policy,
                error="; ".join(validation.errors) if validation.errors else None,
            )
        validation.audit_id = record.audit_id
        return validation

    def execute_sql(self, sql: str) -> QueryResult:
        validation = self._validate(sql)
        if not validation.valid or validation.rewritten_sql is None:
            details = "; ".join(validation.errors) or "unknown validation error"
            self._write_audit_record(
                operation="execute_sql",
                sql=sql,
                rewritten_sql=validation.rewritten_sql,
                validation=validation,
                valid=validation.valid,
                executed=False,
                access_policy=validation.access_policy,
                error=details,
            )
            # The audit record keeps the full errors; the message leaves out hidden names.
            public = "; ".join(public_errors(validation.errors)) or details
            raise SQLValidationError(f"SQL validation failed: {public}")
        try:
            result = self._run(validation)
        except CostLimitError as exc:
            self._write_audit_record(
                operation="execute_sql",
                sql=sql,
                rewritten_sql=validation.rewritten_sql,
                validation=validation,
                valid=True,
                executed=False,
                access_policy=validation.access_policy,
                error=f"Cost guard: {exc}",
                bytes_scanned=exc.estimate.bytes_scanned if exc.estimate else None,
            )
            raise
        result.rows = self._apply_masking(result.rows, validation)
        result.access_policy = validation.access_policy
        record = self._write_audit_record(
            operation="execute_sql",
            sql=sql,
            rewritten_sql=result.sql,
            validation=validation,
            valid=True,
            executed=True,
            row_count=result.row_count,
            execution_time_ms=result.execution_time_ms,
            access_policy=validation.access_policy,
            bytes_scanned=result.bytes_scanned,
            warehouse_cost_usd=result.warehouse_cost_usd,
        )
        validation.audit_id = record.audit_id
        result.audit_id = record.audit_id
        return result

    def ask(self, question: str) -> QueryPilotAnswer:
        """Generate, validate and run SQL for ``question``, repairing it when needed.

        Up to ``max_generation_attempts`` generations in total. A query that
        fails validation is sent back with the cleaned errors and "did you
        mean" hints; one that fails in the database is sent back with the
        cleaned database error; one that returns no rows gets one review
        asking to double-check filters and literals (if the model returns the
        same SQL, the empty result stands). Generators without ``repair`` get a
        single attempt. Raises ``ValueError`` with the last error on failure.
        """
        run = self._generate_and_run(question)
        if run.error is not None or run.result is None or run.validation is None:
            self._write_audit_record(
                operation="ask",
                question=question,
                sql=run.sql,
                rewritten_sql=run.validation.rewritten_sql if run.validation else None,
                validation=run.validation,
                valid=bool(run.validation and run.validation.valid),
                executed=False,
                access_policy=run.validation.access_policy if run.validation else {},
                error=run.audit_error or run.error,
                vote=run.vote,
                bytes_scanned=run.rejected_bytes,
                **_tier_fields(run),
            )
            if run.error_kind == UPSTREAM:
                raise UpstreamError(run.error)
            raise ValueError(run.error or "SQL validation failed: unknown validation error")

        generated = run.generated
        validation = run.validation
        result = run.result
        explanation = generated.explanation or explain_result(question, result.sql, result.rows)
        record = self._write_audit_record(
            operation="ask",
            question=question,
            sql=generated.sql,
            rewritten_sql=result.sql,
            validation=validation,
            valid=True,
            executed=True,
            row_count=result.row_count,
            execution_time_ms=result.execution_time_ms,
            access_policy=validation.access_policy,
            verified_id=run.verified_id,
            metric=run.metric,
            vote=run.vote,
            bytes_scanned=result.bytes_scanned,
            warehouse_cost_usd=result.warehouse_cost_usd,
            **_tier_fields(run),
        )
        return QueryPilotAnswer(
            audit_id=record.audit_id,
            question=question,
            sql=result.sql,
            generated_sql=generated.sql,
            rows=result.rows,
            truncated=result.truncated,
            explanation=explanation,
            validation=validation,
            execution_time_ms=result.execution_time_ms,
            access_policy=validation.access_policy,
            tier=run.tier,
            escalated=run.escalated,
            escalation_reason=run.escalation_reason,
            verified_id=run.verified_id,
            metric=run.metric,
            vote=run.vote,
            bytes_scanned=result.bytes_scanned,
            warehouse_cost_usd=result.warehouse_cost_usd,
            source=result.source,
        )

    def _generate_and_run(self, question: str) -> _GenerationRun:
        """The generate -> validate -> execute -> repair loop shared by ``ask`` and evals.

        Validation and recoverable database errors are reported on the run
        along with the outcome and per-stage timings. The attempt plan
        (``generation.cascade.start_attempts``) sets the attempt budget and, for
        a ``CascadeSQLGenerator``, moves to the next tier when a tier's budget
        runs out on one of its escalation triggers (after a vote, when the
        cascade has ``voting`` and the failing tier is the first).

        A result that ran but fails a result-shape check (``execution.shape``)
        is handled like an empty one: one review, then the ``shape`` trigger,
        with the result kept as the fallback answer.

        A question with a verified entry (``find_verified``) is answered with its
        SQL first; the model is called only if that SQL no longer validates or runs.
        """
        require_size(question, MAX_QUESTION_BYTES, "Question")
        served = self._serve_verified(question)
        if served is not None:
            return served
        run = _GenerationRun()
        attempts = start_attempts(self.generator, self.config.max_generation_attempts)
        run.attempts = attempts
        context = self.schema_for_prompt(question)
        hint_schema = self.visible_schema()

        started = time.perf_counter()
        generated = self._generate(question, context, attempts)
        run.generate_ms = _elapsed_ms(started)
        run.generated = generated
        reviewed_empty = False
        reviewed_shape = False
        expanded = False
        # A valid query that returned no rows or a flagged result, kept in case
        # a later attempt fails (a flagged result is preferred to an empty one).
        fallback: _Answer | None = None

        def fail_over(reason: str) -> str:
            """After a tier's failure on ``reason``: vote, escalate, or stop."""
            nonlocal generated, reviewed_empty, reviewed_shape
            if attempts.should_vote(reason):
                started = time.perf_counter()
                winner = self._vote(question, context, attempts)
                run.generate_ms += _elapsed_ms(started)
                if winner is not None:
                    run.succeed(*winner, tier=attempts.label)
                    return _ANSWERED
            if not attempts.escalate(reason):
                return _STOPPED
            # The next tier starts afresh: it gets its own reviews.
            reviewed_empty = reviewed_shape = False
            started = time.perf_counter()
            generated = self._generate(question, context, attempts)
            run.generate_ms += _elapsed_ms(started)
            run.generated = generated
            return _ESCALATED

        while True:
            metric_error: str | None = None
            if generated.sql is None and generated.metric is not None:
                # The model chose a named metric: compile it, then validate and run the
                # SQL like any other (access policy included).
                generated, metric_error = self._compile_generated(generated)
                run.generated = generated
            if metric_error is not None:
                assert generated.metric is not None
                sql = generated.metric.model_dump_json(exclude_defaults=True)
                run.sql = sql
                validation = ValidationResult(valid=False, readonly=True, errors=[metric_error])
                run.validation = validation
                run.failure, run.error = "validation", f"Metric query failed: {metric_error}"
                run.audit_error = run.error
                feedback = [metric_error]
                outcome = "validation"
            else:
                if generated.sql is None:
                    if attempts.has_attempts and not expanded and self._schema_was_pruned(context):
                        # The model could not answer from the pruned schema (often a table the
                        # question names only indirectly): retry once with a much larger context.
                        expanded = True
                        context = self.schema_for_prompt(
                            question, token_budget=self.config.schema_token_budget * _EXPANDED_BUDGET_FACTOR
                        )
                        started = time.perf_counter()
                        generated = self._generate(question, context, attempts)
                        run.generate_ms += _elapsed_ms(started)
                        run.generated = generated
                        run.repair_attempts += 1
                        continue
                    details = "; ".join(clean_error(e) for e in generated.errors) or "no SQL was returned"
                    if run.failure is None or run.failure == "generation":
                        run.failure = "generation"
                        run.error = f"Could not generate SQL: {details}"
                    step = fail_over("no_sql")
                    if step == _ANSWERED:
                        return run
                    if step == _ESCALATED:
                        continue
                    break

                sql = generated.sql
                run.sql = sql
                started = time.perf_counter()
                validation = self.validate_sql(sql)
                run.validate_ms += _elapsed_ms(started)
                run.validation = validation

                outcome: str
                if not validation.valid or validation.rewritten_sql is None:
                    fix = (
                        fix_unknown_column(validation.errors, hint_schema, sql)
                        if run.deterministic_repairs < _MAX_DETERMINISTIC_REPAIRS
                        else None
                    )
                    if fix is not None:
                        # One misspelled column with a single close match: rename it and
                        # validate again, without a model call or an attempt.
                        run.deterministic_repairs += 1
                        self._write_audit_record(
                            operation="repair_sql",
                            question=question,
                            sql=fix.sql,
                            executed=False,
                            details={
                                "repair": "deterministic",
                                "column": fix.column,
                                "replacement": fix.replacement,
                            },
                            tier=attempts.label,
                        )
                        generated = generated.model_copy(update={"sql": fix.sql, "metric": None})
                        run.generated = generated
                        continue
                    # The model sees errors without the names of hidden tables and columns;
                    # the audit record (audit_error) keeps the originals.
                    errors = public_errors(validation.errors)
                    details = "; ".join(errors) or "unknown validation error"
                    run.failure, run.error = "validation", f"SQL validation failed: {details}"
                    full = "; ".join(clean_error(error) for error in validation.errors)
                    run.audit_error = f"SQL validation failed: {full or details}"
                    hints = repair_hints(errors, hint_schema, sql)
                    feedback = errors + [f"Hint: {hint}" for hint in hints]
                    outcome = "validation"
                else:
                    started = time.perf_counter()
                    try:
                        result = self._execute_validated(validation)
                    except ResultSizeLimitError:
                        raise
                    except CostLimitError as exc:
                        # Rejected before it ran: say what it would scan and how to narrow it.
                        run.execute_ms += _elapsed_ms(started)
                        run.failure = "execution"
                        run.error = run.audit_error = f"Cost guard: {exc}"
                        run.rejected_bytes = exc.estimate.bytes_scanned if exc.estimate else None
                        run.cost_rejections += 1
                        feedback = exc.feedback
                        outcome = "execution"
                    except Exception as exc:  # noqa: BLE001 - database errors become feedback
                        run.execute_ms += _elapsed_ms(started)
                        if classify_error(exc).kind == UPSTREAM:
                            # Not the SQL's fault: a repair would only "fix" SQL that was fine.
                            run.failure, run.error_kind = "execution", UPSTREAM
                            run.error = (
                                "Upstream failure (not a SQL error): the database connection or "
                                f"service failed ({type(getattr(exc, 'orig', None) or exc).__name__})."
                            )
                            run.audit_error = f"Upstream failure: {clean_db_message(exc)}"
                            return run
                        # The model's own SQL, not the rewritten one: redaction keeps its
                        # names and literals but not row-filter values.
                        lines = describe_db_error(exc, hint_schema, sql)
                        run.failure = "execution"
                        run.error = f"SQL execution failed: {lines[0].removeprefix('Database error: ')}"
                        run.audit_error = f"SQL execution failed: {clean_db_message(exc)}"
                        feedback = [lines[0], *(f"Hint: {hint}" for hint in lines[1:])]
                        outcome = "execution"
                    else:
                        run.execute_ms += _elapsed_ms(started)
                        issues = self._shape_issues(question, sql, result)
                        if result.row_count > 0 and not issues:
                            run.succeed(generated, validation, result, tier=attempts.label)
                            return run
                        answer: _Answer = (generated, validation, result, attempts.label)
                        fallback = _prefer(fallback, answer)
                        run.failure, run.error, run.audit_error = None, None, None
                        outcome = "shape" if issues else "empty"
                        reviewed = reviewed_shape if issues else reviewed_empty
                        if reviewed or not attempts.can_repair:
                            step = fail_over(outcome)
                            if step == _ANSWERED:
                                return run
                            if step == _ESCALATED:
                                continue
                            run.succeed(*fallback[:3], tier=fallback[3])
                            return run
                        if issues:
                            reviewed_shape = True
                            feedback = [SHAPE_FEEDBACK, *issues]
                        else:
                            reviewed_empty = True
                            feedback = [EMPTY_RESULT_FEEDBACK]

            run.feedback.append(feedback)
            if not attempts.can_repair:
                step = fail_over(outcome)
                if step == _ANSWERED:
                    return run
                if step == _ESCALATED:
                    continue
                break

            started = time.perf_counter()
            with self._generation_budget.reserve():
                generated = attempts.repair(
                    question,
                    context,
                    self.config.max_rows,
                    sql,
                    _repair_validation(validation, feedback),
                )
            run.repair_ms += _elapsed_ms(started)
            run.repair_attempts += 1
            run.generated = generated
            if outcome in ("empty", "shape") and generated.sql is not None and _same_sql(
                generated.sql, (sql, validation.rewritten_sql), self.config.dialect
            ):
                # The model stands by its result.
                step = fail_over(outcome)
                if step == _ANSWERED:
                    return run
                if step == _ESCALATED:
                    continue
                break

        if fallback is not None:
            run.succeed(*fallback[:3], tier=fallback[3])
        else:
            run.tier = attempts.label
        return run

    def _vote(
        self, question: str, context: DatabaseSchema, attempts: AttemptPlan
    ) -> tuple[GeneratedSQL, ValidationResult, QueryResult] | None:
        """Hold the first tier's vote (``generation.voting``); the winning answer, or None.

        Samples are drawn in parallel within the generation budget; each is then
        validated and run here, one at a time, like any answer.
        """
        assert attempts.voting is not None
        count = attempts.voting.samples
        budget = self._generation_budget

        def sample() -> GeneratedSQL:
            with budget.reserve(wait=_VOTE_SLOT_WAIT_SECONDS):
                return attempts.sample(question, context, self.config.max_rows)

        drawn = draw_samples(sample, count, question=question, max_workers=budget.max_concurrent)
        candidates = [self._judge_candidate(question, generated, attempts.label) for generated in drawn]
        winner, agreeing = select_majority(candidates, count)
        valid = sum(1 for candidate in candidates if candidate.rejected is None)
        attempts.vote = VoteSummary(samples=count, valid=valid, agreeing=agreeing, selected=winner is not None)
        self._write_audit_record(
            operation="vote",
            question=question,
            sql=winner.generated.sql if winner is not None else None,
            executed=winner is not None,
            details=attempts.vote.model_dump(),
            tier=attempts.label,
        )
        if winner is None:
            return None
        assert winner.validation is not None and winner.result is not None
        return winner.generated, winner.validation, winner.result

    def _judge_candidate(self, question: str, generated: GeneratedSQL, tier: str | None) -> Candidate:
        """Validate and run one voting sample; a rejected candidate does not vote."""
        self._write_audit_record(
            operation="generate_sql",
            question=question,
            sql=generated.sql,
            error="; ".join(generated.errors) if generated.errors else None,
            executed=generated.sql is not None,
            tier=tier,
            details={"vote": True},
        )
        if generated.sql is None and generated.metric is not None:
            generated, metric_error = self._compile_generated(generated)
            if metric_error is not None:
                return Candidate(generated, rejected="validation")
        if generated.sql is None:
            return Candidate(generated, rejected="no_sql")
        validation = self.validate_sql(generated.sql)
        if not validation.valid or validation.rewritten_sql is None:
            return Candidate(generated, validation, rejected="validation")
        try:
            result = self._execute_validated(validation)
        except ResultSizeLimitError:
            raise
        except Exception:  # noqa: BLE001 - a sample the database rejects does not vote
            return Candidate(generated, validation, rejected="execution")
        if result.row_count == 0:
            return Candidate(generated, validation, result, rejected="empty")
        if self._shape_issues(question, generated.sql, result):
            return Candidate(generated, validation, result, rejected="shape")
        return Candidate(generated, validation, result)

    def _shape_issues(self, question: str, sql: str, result: QueryResult) -> list[str]:
        """Result-shape problems (``execution.shape``); empty when checks are off or none apply."""
        if not self.config.result_checks or result.row_count == 0:
            return []
        return shape_issues(
            question, sql, result.rows, dialect=self.config.dialect, table_rows=self._table_row_count
        )

    def _table_row_count(self, table: str) -> int | None:
        """Rows in ``table`` (as the query wrote it) that this client may read, row filters
        applied; cached until ``refresh_schema``. None when it cannot be counted."""
        cache = self._schema_cache
        # Row filters differ by caller: one caller's count never answers another's.
        key = (self._policy_key(), table)
        if key in cache.row_counts:
            return cache.row_counts[key]
        count: int | None = None
        validation = self.validator.validate(f"SELECT COUNT(*) AS n FROM {table}", self.get_schema())
        if validation.valid and validation.rewritten_sql is not None:
            try:
                rows = self._run(validation).rows
            except Exception:  # noqa: BLE001 - an uncountable table is not checked
                rows = []
            if rows:
                value = next(iter(rows[0].values()), None)
                count = int(value) if isinstance(value, (int, float)) else None
        with cache.lock:
            cache.row_counts[key] = count
        return count

    def _compile_generated(self, generated: GeneratedSQL) -> tuple[GeneratedSQL, str | None]:
        """``generated`` with its metric request compiled to SQL, or the reason it could not be."""
        assert generated.metric is not None
        try:
            compiled = self.compile_metric(generated.metric)
        except MetricError as exc:
            return generated, str(exc)
        return generated.model_copy(update={"sql": compiled.sql}), None

    def _serve_verified(self, question: str) -> _GenerationRun | None:
        """Answer ``question`` with its verified SQL, or None to fall back to the model.

        The SQL goes through ``validate_sql`` (read-only rules, allowed tables,
        access policy and row filters) and runs like any other query; an entry
        that no longer validates or runs is turned down (audited as a
        ``verified_query`` record) and the question goes to the model.
        """
        entry = self.find_verified(question)
        if entry is None:
            return None
        run = _GenerationRun(verified_id=entry.id)
        started = time.perf_counter()
        validation = self.validate_sql(entry.sql)
        run.validate_ms = _elapsed_ms(started)
        reason: str
        if validation.valid and validation.rewritten_sql is not None:
            started = time.perf_counter()
            try:
                result = self._execute_validated(validation)
            except ResultSizeLimitError:
                raise
            except Exception as exc:  # noqa: BLE001 - fall back to the model
                reason = f"SQL execution failed: {clean_db_message(exc)}"
            else:
                run.execute_ms = _elapsed_ms(started)
                generated = GeneratedSQL(question=question, sql=entry.sql)
                run.succeed(generated, validation, result)
                return run
        else:
            reason = "SQL validation failed: " + "; ".join(clean_error(e) for e in validation.errors)
        self._write_audit_record(
            operation="verified_query",
            question=question,
            sql=entry.sql,
            executed=False,
            error=reason,
            verified_id=entry.id,
        )
        return None

    def _generate(self, question: str, context: DatabaseSchema, attempts: AttemptPlan) -> GeneratedSQL:
        """One ``generate`` call from the attempt plan's current tier, audited like ``generate_sql``."""
        with self._generation_budget.reserve():
            generated = attempts.generate(question, context, self.config.max_rows)
        self._write_audit_record(
            operation="generate_sql",
            question=question,
            sql=generated.sql,
            error="; ".join(generated.errors) if generated.errors else None,
            executed=generated.sql is not None,
            tier=attempts.label,
        )
        return generated

    def _schema_was_pruned(self, context: DatabaseSchema) -> bool:
        return len(context.tables) < len(self.visible_schema().tables)

    def _execute_validated(self, validation: ValidationResult) -> QueryResult:
        assert validation.rewritten_sql is not None
        result = self._run(validation)
        result.rows = self._apply_masking(result.rows, validation)
        result.access_policy = validation.access_policy
        return result

    def _run(self, validation: ValidationResult) -> QueryResult:
        """Run validated SQL with its bind parameters, as the caller's database role if any.

        With a ``cost_guard`` cap, the warehouse's estimate comes first and a
        query over the cap raises ``CostLimitError`` without running.
        """
        assert validation.rewritten_sql is not None
        role = self.identity.db_role if self.identity is not None else None
        guard = self.config.cost_guard
        # With the row cap applied, one extra row is fetched and dropped below, so
        # ``truncated`` is exact; the reported SQL is the capped one.
        sql, params = validation.fetch_sql or validation.rewritten_sql, validation.parameters
        scan = (
            estimate_scan(self.connector, sql, params, role=role, on_error=guard.on_estimate_error)
            if guard.caps
            else None
        )
        rejection = check_scan(scan, guard)
        if rejection is not None:
            raise rejection
        result = execute(self.connector, sql, params, role=role)
        if validation.fetch_sql is not None:
            result.sql = validation.rewritten_sql
            cap = self.config.max_rows
            if len(result.rows) > cap:
                result.rows = result.rows[:cap]
                result.row_count = cap
                result.truncated = True
        result.source = self._source(validation)
        connector = self.connector
        processed, billed = connector.scanned_bytes() if isinstance(connector, BaseConnector) else (None, None)
        return attach_cost(
            result,
            guard,
            engine=getattr(self.connector, "backend", None),
            scan=scan,
            processed=processed,
            billed=billed,
        )

    def toolkit(self, **options: Any) -> QueryPilotToolkit:
        """All agent tools (list_tables, describe_table, run_sql, ...) bound to this client.

        Options are passed to ``QueryPilotToolkit``, e.g. ``include_ask=True``.
        """
        return QueryPilotToolkit(self, **options)

    def as_openai_tools(self) -> list[dict[str, Any]]:
        return self.toolkit().openai_tools()

    def as_anthropic_tools(self) -> list[dict[str, Any]]:
        return self.toolkit().anthropic_tools()

    def handle_tool_call(
        self, name: str, arguments: dict[str, Any] | str | None = None
    ) -> dict[str, Any]:
        """Run an OpenAI or Anthropic tool call; errors come back as ``{"ok": False, ...}``."""
        return self.toolkit().dispatch(name, arguments)

    def handle_anthropic_tool_call(self, tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
        return self.handle_tool_call(tool_name, tool_input)

    def get_audit_records(self, limit: int = 100) -> list[QueryAuditRecord]:
        return self.audit_sink.recent(limit)

    def with_audit_metadata(self, metadata: AuditMetadata | None) -> QueryPilot:
        """A copy that writes ``metadata`` on its audit records; it acts for the same caller,
        whose name replaces any ``actor`` in ``metadata``."""
        return self._copy(self.identity, metadata or AuditMetadata())

    def as_user(self, identity: Identity | str | None) -> QueryPilot:
        """A copy that acts for ``identity``: its access policy, attributes and database role.

        A name is looked up in ``identities`` (an unregistered name is a caller
        with no groups or attributes). With ``access_policies`` configured, a
        caller no rule matches, and ``None``, get the deny policy. The caller's
        name is the ``actor`` on every audit record. Caches (schema, sample
        values) are shared with this client.
        """
        if isinstance(identity, str):
            identity = self.identities.resolve(identity) if self.identities else Identity(name=identity)
        metadata = self.audit_metadata.model_copy(update={"actor": None})
        return self._copy(identity, metadata)

    def _copy(self, identity: Identity | None, metadata: AuditMetadata) -> QueryPilot:
        scoped = QueryPilot(
            connector=self._connector_for(identity),
            config=self._base_config,
            generator=self.generator,
            audit_sink=self.audit_sink,
            audit_metadata=metadata,
            verified=self.verified,
            verified_examples=self.verified_examples,
            metrics=self.metrics,
            identities=self.identities,
            identity=identity,
        )
        scoped._schema_connector = self._schema_connector
        scoped._schema_cache = self._schema_cache
        scoped._generation_budget = self._generation_budget
        scoped._caller_connectors = self._caller_connectors
        scoped._connect_kwargs = self._connect_kwargs
        return scoped

    def _connector_for(self, identity: Identity | None) -> BaseConnector:
        """The caller's own connection (``Identity.database_url``), else the shared one."""
        url = identity.database_url if identity is not None else None
        if not url:
            return self._schema_connector
        with self._schema_cache.lock:
            connector = self._caller_connectors.get(url)
            if connector is None:
                connector = create_connector(
                    url,
                    self._base_config.dialect,
                    timeout_seconds=self._base_config.timeout_seconds,
                    schemas=self._connect_kwargs.get("schemas"),
                    engine_kwargs=self._connect_kwargs.get("engine_kwargs"),
                )
                connector.cost_guard = self._base_config.cost_guard
                self._caller_connectors[url] = connector
        return connector

    def _policy_key(self) -> str:
        """A fingerprint of everything that decides what this client may read."""
        config = self.config
        payload = {
            "policy": config.access_policy.model_dump(),
            "attributes": config.identity_attributes,
            "allowed": config.allowed_tables,
            "blocked": config.blocked_tables,
            "deny": config.deny_all,
            "role": self.identity.db_role if self.identity is not None else None,
            "connector": id(self.connector),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()

    def _write_audit_record(self, operation: str, **kwargs) -> QueryAuditRecord:
        kwargs.setdefault("policy", self.config.policy_name)
        record = QueryAuditRecord.create(
            operation=operation,
            metadata=self.audit_metadata,
            **kwargs,
        )
        self.audit_sink.write(record)
        return record

    def _apply_masking(self, rows: list[dict], validation: ValidationResult) -> list[dict]:
        masks = validation.output_masks
        if not rows or not any(masks):
            return rows

        # Masks follow column lineage by position through aliases and derived
        # tables. If the row shape does not match
        # the analyzed projection, mask every value rather than guess.
        strongest = min((mode for mode in masks if mode), key=MASK_STRENGTH.__getitem__)
        masked_rows = []
        for row in rows:
            if len(row) != len(masks):
                masked_rows.append({key: _mask_value(value, strongest) for key, value in row.items()})
                continue
            masked_rows.append(
                {
                    key: _mask_value(value, mode) if mode else value
                    for (key, value), mode in zip(row.items(), masks)
                }
            )
        return masked_rows


def _resolved_metadata(
    metadata: AuditMetadata | None, identity: Identity | None, *, resolving: bool
) -> AuditMetadata:
    """Audit metadata whose actor is the resolved caller, never a name the request claimed.

    With identities configured (``resolving``) an unidentified caller has no actor;
    without them the request's own ``actor`` is kept, as before.
    """
    metadata = metadata or AuditMetadata()
    if identity is None and not resolving:
        return metadata
    return metadata.model_copy(update={"actor": identity.name if identity is not None else None})


def _mask_value(value: Any, mode: str) -> Any:
    if mode == "null":
        return None
    if mode == "hash":
        import hashlib

        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()
    return "[REDACTED]"


EMPTY_RESULT_FEEDBACK = (
    "The query ran without errors but returned no rows. Double-check the filters and "
    "literal values against the stored values shown as e.g. samples in the schema "
    "(spelling, case, date and number formats) and the join conditions. If no rows is "
    "the correct answer, return the same query unchanged."
)


class _SchemaCache:
    """The introspected schema, shared by a client and its ``with_audit_metadata`` copies."""

    def __init__(self) -> None:
        self.schema: DatabaseSchema | None = None
        # Table row counts for the fan-out check (execution.shape), keyed by the table as queried.
        self.row_counts: dict[tuple[str, str], int | None] = {}
        # When ``schema`` was read from the database.
        self.loaded_at: datetime | None = None
        self.lock = threading.Lock()


@dataclass
class _GenerationRun:
    """Outcome of ``QueryPilot._generate_and_run``."""

    generated: GeneratedSQL | None = None
    sql: str | None = None
    validation: ValidationResult | None = None
    result: QueryResult | None = None
    # "generation", "validation" or "execution" when the run failed.
    failure: str | None = None
    # ``error`` is safe to show the caller (no hidden names, no stored values);
    # ``audit_error`` is the unredacted version for audit records and evals.
    error: str | None = None
    audit_error: str | None = None
    # "upstream" when the run stopped on a connection or warehouse-service failure:
    # not repaired, not escalated, raised as ``UpstreamError``.
    error_kind: str | None = None
    repair_attempts: int = 0
    # Misspelled columns renamed without a model call (validation.autofix).
    deterministic_repairs: int = 0
    # Feedback sent with each repair request, in order.
    feedback: list[list[str]] = field(default_factory=list)
    generate_ms: int = 0
    validate_ms: int = 0
    repair_ms: int = 0
    execute_ms: int = 0
    attempts: AttemptPlan | None = None
    # The cascade tier that produced the answer (or tried last, on failure);
    # None for a plain generator.
    tier: str | None = None
    # The verified query that answered without a model call.
    verified_id: int | None = None
    # The named metric the answer's SQL was compiled from.
    metric: str | None = None
    # Queries the cost guard rejected before they ran, and the estimated bytes of the last.
    cost_rejections: int = 0
    rejected_bytes: int | None = None

    @property
    def escalated(self) -> bool:
        return bool(self.attempts and self.attempts.escalated)

    @property
    def escalation_reason(self) -> str | None:
        return self.attempts.escalation_reason if self.attempts else None

    @property
    def vote(self) -> VoteSummary | None:
        return self.attempts.vote if self.attempts else None

    def succeed(
        self,
        generated: GeneratedSQL,
        validation: ValidationResult,
        result: QueryResult,
        *,
        tier: str | None = None,
    ) -> None:
        self.tier = tier
        self.metric = generated.metric.name if generated.metric is not None else None
        self.generated = generated
        self.sql = generated.sql
        self.validation = validation
        self.result = result
        self.failure = None
        self.error = None
        self.audit_error = None


def _repair_validation(validation: ValidationResult, feedback: list[str]) -> ValidationResult:
    """The validation handed to ``repair``: the feedback as errors, without the fields
    that can name hidden objects or show row-filter predicates."""
    return validation.model_copy(
        update={
            "valid": False,
            "errors": feedback,
            "rewritten_sql": None,
            "blocked_reason": None,
            "policy_checks": [],
            "access_policy": {},
        }
    )


def _prefer(current: _Answer | None, candidate: _Answer) -> _Answer:
    """The fallback to keep: the latest answer, unless it is empty and the kept one has rows."""
    if current is not None and candidate[2].row_count == 0 and current[2].row_count > 0:
        return current
    return candidate


# Validation errors a newer schema could clear: names the cached schema doesn't have.
_UNKNOWN_NAME_ERRORS = ("Unknown table:", "Unknown column:", "Unknown table qualifier:")


def _only_unknown_names(errors: list[str]) -> bool:
    return bool(errors) and all(error.startswith(_UNKNOWN_NAME_ERRORS) for error in errors)


def _tier_fields(run: _GenerationRun) -> dict[str, Any]:
    """Cascade fields for the ``ask`` audit record (empty for a plain generator)."""
    if run.attempts is None or not run.attempts.cascade:
        return {}
    return {
        "tier": run.tier,
        "escalated": run.escalated,
        "escalation_reason": run.escalation_reason,
    }


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _same_sql(candidate: str, previous: tuple[str | None, ...], dialect: str) -> bool:
    """True when ``candidate`` is one of ``previous`` up to formatting."""
    normalized = _normalize_sql(candidate, dialect)
    return any(sql is not None and _normalize_sql(sql, dialect) == normalized for sql in previous)


def _normalize_sql(sql: str, dialect: str) -> str:
    text = sql.strip().rstrip(";").strip()
    try:
        return sqlglot.parse_one(text, read=dialect).sql(dialect=dialect, normalize=True)
    except Exception:  # noqa: BLE001 - fall back to whitespace/case folding
        return " ".join(text.lower().split())
