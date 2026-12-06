from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, ScopeType, traverse_scope

from querypilot.access.policy import MASK_STRENGTH, AccessPolicy
from querypilot.core.config import QueryPilotConfig
from querypilot.core.limits import MAX_SQL_BYTES, InputSizeLimitError, require_size
from querypilot.core.types import (
    DatabaseSchema,
    PolicyCheck,
    TableSchema,
    ValidationResult,
)

# Registers the ``foundry`` sqlglot dialect (Ontology SQL).
from querypilot.trace.foundry_sql import FOUNDRY_DIALECT, ontology_sql_problems

_QUERY_TYPES = (exp.Select, exp.Union, exp.Intersect, exp.Except)
_SET_OPERATION_TYPES = (exp.Union, exp.Intersect, exp.Except)
# sqlglot renamed ScopeType.UNION to SET_OPERATION; support both.
_SET_OPERATION_SCOPE = ScopeType["SET_OPERATION" if "SET_OPERATION" in ScopeType.__members__ else "UNION"]


class SQLValidator:
    def __init__(self, config: QueryPilotConfig) -> None:
        self.config = config

    def validate(self, sql: str, schema: DatabaseSchema) -> ValidationResult:
        try:
            require_size(sql, MAX_SQL_BYTES, "SQL")
        except InputSizeLimitError as exc:
            return ValidationResult(
                valid=False, readonly=False, risk_level="high", blocked_reason=str(exc), errors=[str(exc)]
            )
        errors: list[str] = []
        warnings: list[str] = []
        checks: list[PolicyCheck] = []
        readonly = True
        stripped = sql.strip().rstrip(";")
        blocked_reason: str | None = None
        risk_level = "low"

        try:
            statements = sqlglot.parse(stripped, read=self.config.dialect)
        except (sqlglot.errors.SqlglotError, RecursionError) as exc:
            blocked_reason = f"SQL parse error: {exc}"
            checks.append(
                PolicyCheck(
                    name="parseable",
                    passed=False,
                    message=blocked_reason,
                    severity="critical",
                )
            )
            return ValidationResult(
                valid=False,
                readonly=False,
                risk_level="critical",
                blocked_reason=blocked_reason,
                policy_checks=checks,
                query_fingerprint=_fingerprint(stripped),
                warnings=warnings,
                errors=[blocked_reason],
            )

        if len(statements) != 1:
            readonly = False
            blocked_reason = "Multiple SQL statements are not allowed."
            errors.append(blocked_reason)
            checks.append(
                PolicyCheck(
                    name="single_statement",
                    passed=False,
                    message=blocked_reason,
                    severity="critical",
                )
            )
            return ValidationResult(
                valid=False,
                readonly=False,
                risk_level="critical",
                blocked_reason=blocked_reason,
                policy_checks=checks,
                query_fingerprint=_fingerprint(stripped),
                warnings=warnings,
                errors=errors,
            )

        checks.append(
            PolicyCheck(
                name="single_statement",
                passed=True,
                message="SQL contains one statement.",
            )
        )

        expression = statements[0]
        checks.append(PolicyCheck(name="parseable", passed=True, message="SQL parsed successfully."))

        is_query = isinstance(expression, _QUERY_TYPES)
        if not is_query:
            readonly = False
            errors.append("Only SELECT queries are allowed.")
            blocked_reason = blocked_reason or "Only SELECT queries are allowed."
            risk_level = _max_risk(risk_level, "critical")
            checks.append(
                PolicyCheck(
                    name="readonly_select",
                    passed=False,
                    message="Only SELECT queries are allowed.",
                    severity="critical",
                )
            )
        else:
            checks.append(
                PolicyCheck(
                    name="readonly_select",
                    passed=True,
                    message="Statement is read-only SELECT.",
                )
            )

        write_operation = non_readonly_operation(expression)
        # Every query shape, set operations included: a write in one UNION branch's CTE
        # is as much a write as one in a plain SELECT.
        if is_query and write_operation is not None:
            readonly = False
            operation_error = (
                f"SQL contains a non-read-only operation: {write_operation}"
            )
            errors.append(operation_error)
            blocked_reason = blocked_reason or operation_error
            risk_level = _max_risk(risk_level, "critical")
            checks.append(
                PolicyCheck(
                    name="statement_safety",
                    passed=False,
                    message=operation_error,
                    severity="critical",
                )
            )
        else:
            checks.append(
                PolicyCheck(
                    name="statement_safety",
                    passed=True,
                    message="No nested write or administrative operation found.",
                )
            )

        if self.config.dialect == FOUNDRY_DIALECT:
            # Ontology SQL rejects some Spark functions; report them before the engine does.
            for problem in ontology_sql_problems(sql, expression)[0]:
                errors.append(problem)
                checks.append(PolicyCheck(name="dialect_support", passed=False, message=problem, severity="medium"))

        function_error = _function_policy_error(expression, self.config)
        if function_error is not None:
            errors.append(function_error)
            blocked_reason = blocked_reason or function_error
            risk_level = _max_risk(risk_level, "high")
            checks.append(
                PolicyCheck(
                    name="function_safety",
                    passed=False,
                    message=function_error,
                    severity="high",
                )
            )
        else:
            checks.append(
                PolicyCheck(
                    name="function_safety",
                    passed=True,
                    message="SQL functions satisfy policy.",
                )
            )

        source_error = _executable_comment_error(stripped, self.config.dialect) or (
            _external_source_error(expression)
        )
        if source_error is not None:
            readonly = False
            errors.append(source_error)
            blocked_reason = blocked_reason or source_error
            risk_level = _max_risk(risk_level, "critical")
            checks.append(
                PolicyCheck(
                    name="source_safety",
                    passed=False,
                    message=source_error,
                    severity="critical",
                )
            )
        else:
            checks.append(
                PolicyCheck(
                    name="source_safety",
                    passed=True,
                    message="No executable comments or file and URL table references.",
                )
            )

        analysis = _QueryAnalysis()
        if is_query and write_operation is None:
            try:
                analysis = _analyze_query(expression, schema, self.config.access_policy)
            # sqlglot raises several error types on unusual trees; any failure fails closed.
            except Exception as exc:  # noqa: BLE001
                analysis = _QueryAnalysis(errors=[f"Could not analyze query structure: {exc}"])
        if analysis.errors:
            errors.extend(analysis.errors)
            blocked_reason = blocked_reason or analysis.errors[0]
            risk_level = _max_risk(risk_level, "high")

        tables = analysis.tables
        columns = sorted(
            {
                column.name
                for column in expression.find_all(exp.Column)
                if column.name != "*"
            }
        )
        access_policy_summary = self.config.access_policy.summary()

        for table_name in tables:
            table = schema.get_table(table_name)
            if table is None:
                errors.append(f"Unknown table: {table_name}")
                blocked_reason = blocked_reason or f"Unknown table: {table_name}"
                continue
            if self.config.deny_all:
                errors.append(f"{NO_POLICY_ERROR} {table_name}")
                blocked_reason = blocked_reason or f"{NO_POLICY_ERROR} {table_name}"
                continue
            if schema.policy_keys(table) & _lower_set(self.config.blocked_tables or []):
                errors.append(f"Blocked table referenced: {table_name}")
                blocked_reason = blocked_reason or f"Blocked table referenced: {table_name}"
            if self.config.allowed_tables and not (
                schema.policy_keys(table, allow=True) & _lower_set(self.config.allowed_tables)
            ):
                errors.append(f"Table is not in allowed_tables: {table_name}")
                blocked_reason = blocked_reason or f"Table is not in allowed_tables: {table_name}"

        table_policy_passed = not any(
            error.startswith(
                ("Unknown table:", "Blocked table referenced:", "Table is not in allowed_tables:", NO_POLICY_ERROR)
            )
            for error in errors
        )
        checks.append(
            PolicyCheck(
                name="known_tables",
                passed=table_policy_passed,
                message="Referenced tables are known and allowed."
                if table_policy_passed
                else "One or more referenced tables are unknown or disallowed.",
                severity="high" if not table_policy_passed else "low",
            )
        )

        column_refs, column_errors = analysis.column_refs, analysis.column_errors
        if column_errors:
            errors.extend(column_errors)
            blocked_reason = blocked_reason or column_errors[0]

        column_policy_passed = not column_errors
        checks.append(
            PolicyCheck(
                name="known_columns",
                passed=column_policy_passed,
                message="Referenced columns are known and unambiguous."
                if column_policy_passed
                else "One or more referenced columns are unknown or ambiguous.",
                severity="high" if not column_policy_passed else "low",
            )
        )

        access_errors = _access_policy_errors(
            column_refs,
            analysis.star_tables,
            schema,
            self.config.access_policy,
        )
        if access_errors:
            blocked_reason = blocked_reason or access_errors[0]
            errors.extend(access_errors)
            checks.append(
                PolicyCheck(
                    name="access_policy",
                    passed=False,
                    message="Access policy blocked one or more referenced columns.",
                    severity="high",
                )
            )
            risk_level = _max_risk(risk_level, "high")
            access_policy_summary["blocked_columns"] = _blocked_column_summary(access_errors)
        else:
            checks.append(
                PolicyCheck(
                    name="access_policy",
                    passed=True,
                    message="Column access policy satisfied.",
                )
            )

        has_select_star = analysis.has_star
        if has_select_star and self.config.safety_policy.warn_on_select_star:
            warnings.append("SELECT * may expose more data than intended.")
            risk_level = _max_risk(risk_level, "medium")
        if has_select_star and not self.config.safety_policy.allow_select_star:
            blocked_reason = blocked_reason or "SELECT * is disabled by policy."
            errors.append("SELECT * is disabled by policy.")
            checks.append(
                PolicyCheck(
                    name="select_star",
                    passed=False,
                    message="SELECT * is disabled by policy.",
                    severity="high",
                )
            )
            risk_level = _max_risk(risk_level, "high")
        else:
            checks.append(
                PolicyCheck(
                    name="select_star",
                    passed=True,
                    message="SELECT * policy satisfied."
                    if has_select_star
                    else "Query does not use SELECT *.",
                    severity="medium" if has_select_star else "low",
                )
            )

        if self.config.safety_policy.reject_cartesian_joins and _has_cartesian_join(expression):
            blocked_reason = blocked_reason or "Potential Cartesian join detected."
            errors.append("Potential Cartesian join detected.")
            checks.append(
                PolicyCheck(
                    name="join_safety",
                    passed=False,
                    message="Potential Cartesian join detected.",
                    severity="high",
                )
            )
            risk_level = _max_risk(risk_level, "high")
        else:
            checks.append(
                PolicyCheck(
                    name="join_safety",
                    passed=True,
                    message="No obvious Cartesian join detected.",
                )
            )

        output_masks, mask_error = _output_masks(analysis)
        if mask_error is not None:
            errors.append(mask_error)
            blocked_reason = blocked_reason or mask_error
            risk_level = _max_risk(risk_level, "high")

        expression, row_filter_errors, parameters = _apply_row_filters(
            expression,
            analysis,
            schema,
            self.config.access_policy.row_filters,
            self.config.dialect,
            self.config.identity_attributes,
        )
        if row_filter_errors:
            blocked_reason = blocked_reason or row_filter_errors[0]
            errors.extend(row_filter_errors)
            risk_level = _max_risk(risk_level, "high")
        access_policy_summary["row_filters"] = {
            table: filter_sql
            for table, filter_sql in self.config.access_policy.row_filters.items()
            if any(
                (resolved := schema.get_table(name)) is not None
                and table.lower() in schema.policy_keys(resolved)
                for name in tables
            )
        }

        try:
            rewritten_sql, limit_applied = _apply_limit(expression, self.config.max_rows, self.config.dialect)
        except Exception as exc:  # noqa: BLE001 - SQL the generator can't render is refused, not run
            if not errors:
                rewrite_error = f"SQL could not be rewritten for {self.config.dialect}: {type(exc).__name__}"
                errors.append(rewrite_error)
                blocked_reason = blocked_reason or rewrite_error
            rewritten_sql, limit_applied = None, False
        fetch_sql = None
        if limit_applied and rewritten_sql is not None:
            # One row past the cap tells a cut result from one that just fits.
            fetch_sql, _ = _apply_limit(expression, self.config.max_rows + 1, self.config.dialect)
        if parameters and rewritten_sql is not None:
            rewritten_sql = bind_style(rewritten_sql)
            fetch_sql = bind_style(fetch_sql) if fetch_sql is not None else None
        checks.append(
            PolicyCheck(
                name="row_limit",
                passed=True,
                message="Row limit is present and within policy.",
                severity="medium" if limit_applied else "low",
            )
        )

        if errors:
            risk_level = _max_risk(risk_level, _highest_error_risk(checks))

        return ValidationResult(
            valid=not errors,
            readonly=readonly and not errors,
            tables=tables,
            columns=columns,
            limit_applied=limit_applied,
            rewritten_sql=rewritten_sql if not errors else None,
            fetch_sql=fetch_sql if not errors else None,
            risk_level=risk_level,
            blocked_reason=blocked_reason,
            policy_checks=checks,
            query_fingerprint=_fingerprint(rewritten_sql if not errors else stripped),
            access_policy=access_policy_summary,
            output_masks=output_masks if not errors else [],
            parameters=parameters if not errors else {},
            warnings=warnings,
            errors=errors,
        )


def non_readonly_operation(expression: exp.Expression) -> str | None:
    """The first write, DDL or locking operation inside a query, or None."""
    blocked_types = (
        exp.Alter,
        exp.Command,
        exp.Copy,
        exp.Create,
        exp.Delete,
        exp.Drop,
        exp.Insert,
        exp.Into,
        exp.Merge,
        exp.TruncateTable,
        exp.Update,
    )
    for node in expression.walk():
        if isinstance(node, exp.Lock):
            # FOR UPDATE / FOR SHARE / LOCK IN SHARE MODE take row locks: a read-only
            # transaction refuses them, but engines that rely on rollback alone would
            # hold the locks (and block writers) until the rollback.
            return "locking read (FOR UPDATE / FOR SHARE)"
        if isinstance(node, exp.WithTableHint) and _LOCKING_HINTS & set(
            re.findall(r"[a-z]+", node.sql().lower())
        ):
            return f"locking table hint ({node.sql()})"
        if node is expression:
            continue
        if isinstance(node, blocked_types):
            return type(node).__name__.upper()
    return None


# SQL Server table hints that take or hold locks (NOLOCK and READPAST only read).
_LOCKING_HINTS = frozenset(
    {"updlock", "xlock", "tablock", "tablockx", "holdlock", "paglock", "rowlock", "serializable", "repeatableread"}
)


def _function_policy_error(
    expression: exp.Expression,
    config: QueryPilotConfig,
) -> str | None:
    blocked = _lower_set(config.safety_policy.blocked_functions)
    allowed_values = config.safety_policy.allowed_functions
    allowed = _lower_set(allowed_values) if allowed_values is not None else None

    for function in expression.find_all(exp.Func):
        function_name = _function_name(function)
        if function_name in blocked:
            return f"SQL function is blocked by policy: {function_name}"
        if allowed is not None and function_name not in allowed:
            return f"SQL function is not allowed by policy: {function_name}"
    return None


def _executable_comment_error(sql: str, dialect: str) -> str | None:
    # MySQL runs the body of /*! ... */ (MariaDB also /*M! ... */) as SQL, so
    # anything hidden there escapes validation.
    for token in sqlglot.tokenize(sql, read=dialect):
        for comment in token.comments:
            if comment.startswith(("!", "M!")):
                return "Executable comments (/*! ... */) are not allowed."
    return None


def _external_source_error(expression: exp.Expression) -> str | None:
    # DuckDB reads `FROM 'data.csv'` or `FROM 's3://b/x.parquet'` as a file or URL
    # (a replacement scan), so a table name that looks like a path is not a table.
    for table in expression.find_all(exp.Table):
        for part in table.parts:
            if isinstance(part, exp.Identifier) and any(char in part.name for char in "./\\:"):
                return f"Table reference looks like a file path or URL: {part.name}"
    return None


def _function_name(function: exp.Func) -> str:
    if isinstance(function, exp.Anonymous):
        return function.name.lower()
    return function.sql_name().lower()


@dataclass(frozen=True)
class _Output:
    name: str
    sources: frozenset[tuple[str, str]]


@dataclass(frozen=True)
class _Resolution:
    sources: frozenset[tuple[str, str]] = frozenset()
    base_ref: tuple[str, str] | None = None
    error: str | None = None


@dataclass
class _QueryAnalysis:
    tables: list[str] = field(default_factory=list)
    column_refs: list[tuple[str, str]] = field(default_factory=list)
    column_errors: list[str] = field(default_factory=list)
    star_tables: set[str] = field(default_factory=set)
    has_star: bool = False
    # Every reference to a physical table, so row filters can wrap each one in place.
    base_tables: list[tuple[exp.Table, TableSchema]] = field(default_factory=list)
    outputs: list[_Output] = field(default_factory=list)
    outputs_complete: bool = True
    masking_rules: dict[str, dict[str, str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _analyze_query(
    expression: exp.Expression, schema: DatabaseSchema, policy: AccessPolicy
) -> _QueryAnalysis:
    scopes = list(traverse_scope(expression))
    resolver = _ScopeResolver(scopes, schema)
    analysis = _QueryAnalysis()
    seen_tables: set[int] = set()
    column_errors: list[str] = []

    for scope in scopes:
        for table in scope.tables:
            seen_tables.add(id(table))
            if isinstance(scope.sources.get(table.alias_or_name), exp.Table):
                resolved = resolver.table_for(table)
                if resolved is None:
                    analysis.errors.append(f"Unknown table: {table.sql()}")
                else:
                    analysis.base_tables.append((table, resolved))

        if not isinstance(scope.expression, exp.Select):
            continue

        aliases = scope.selected_sources
        if len(aliases) != len({alias.lower() for alias in aliases}):
            analysis.errors.append("Ambiguous table aliases.")

        for column in _own_columns(scope):
            if _is_star(column):
                continue
            resolution = resolver.resolve(scope, column)
            if resolution.error is not None:
                column_errors.append(resolution.error)
            elif resolution.base_ref is not None:
                analysis.column_refs.append(resolution.base_ref)

        for projection in scope.expression.expressions:
            if not _is_star(projection):
                continue
            analysis.has_star = True
            for source in resolver.star_sources(scope, projection):
                if isinstance(source, exp.Table):
                    table = resolver.table_for(source)
                    if table is not None:
                        analysis.star_tables.add(table.qualified_name.lower())

    analysis.errors.extend(
        f"Unknown table: {table.sql()}"
        for table in expression.find_all(exp.Table)
        if id(table) not in seen_tables
    )
    analysis.tables = sorted({table.qualified_name.lower() for _, table in analysis.base_tables})
    analysis.column_errors = list(dict.fromkeys(column_errors))

    root = resolver.scope_for(expression)
    analysis.outputs = resolver.outputs(root) if root is not None else []
    analysis.outputs_complete = root is not None and resolver.complete
    for _, table in analysis.base_tables:
        masks = policy.masks_for(schema.policy_keys(table))
        if masks:
            analysis.masking_rules[table.qualified_name.lower()] = masks
    if analysis.masking_rules and _masked_column_used(expression, scopes, resolver, analysis.masking_rules):
        analysis.errors.append("Masked columns may only be used as direct output columns.")
    return analysis


class _ScopeResolver:
    """Resolves columns and output lineage through CTEs, derived tables, and set operations."""

    def __init__(self, scopes: list[Scope], schema: DatabaseSchema) -> None:
        self.schema = schema
        self.complete = True
        self._by_expression = {id(scope.expression): scope for scope in scopes}
        self._outputs: dict[int, list[_Output]] = {}

    def scope_for(self, node: exp.Expression) -> Scope | None:
        return self._by_expression.get(id(node))

    def table_for(self, source: exp.Table) -> TableSchema | None:
        parts = source.parts
        if not 1 <= len(parts) <= 3 or any(
            not isinstance(part, exp.Identifier) or "." in part.name for part in parts
        ):
            return None
        return self.schema.get_table(".".join(part.name for part in parts))

    def resolve(self, scope: Scope, column: exp.Column) -> _Resolution:
        name = column.name.lower()
        qualifier = column.table.lower() if column.table else None

        for current in _lookup_chain(scope):
            sources = _selected_sources(current)
            if _in_join_condition(current, column):
                # A SEMI/ANTI JOIN's table is not selectable, but its ON clause reads it.
                for source_name, source in current.sources.items():
                    sources.setdefault(source_name.lower(), source)
            if qualifier is not None:
                if qualifier in sources:
                    return self._resolve_in_source(sources[qualifier], name)
                continue
            matches = [source for source in sources.values() if self._has_column(source, name)]
            if len(matches) == 1:
                return self._resolve_in_source(matches[0], name)
            if len(matches) > 1:
                return _Resolution(error=f"Ambiguous column: {name}")
            if current is scope and _is_group_by_alias(scope, column, name):
                # Source columns win over select aliases in GROUP BY, so this is
                # reached only when no source has the name; the alias's own
                # expression is resolved with the projection.
                return _Resolution()

        if any(current.expression.args.get("laterals") for current in _lookup_chain(scope)):
            # LATERAL VIEW explode(...) t AS c adds names the schema cannot know; leave them unjudged.
            self.complete = False
            return _Resolution()
        if qualifier is not None:
            return _Resolution(error=f"Unknown table qualifier: {column.table}")
        return _Resolution(error=f"Unknown column: {name}")

    def star_sources(self, scope: Scope, star: exp.Expression) -> list[exp.Table | Scope]:
        sources = _selected_sources(scope)
        qualifier = star.table if isinstance(star, exp.Column) else ""
        if not qualifier:
            return list(sources.values())
        source = sources.get(qualifier.lower())
        return [source] if source is not None else []

    def outputs(self, scope: Scope) -> list[_Output]:
        key = id(scope)
        if key in self._outputs:
            return self._outputs[key]
        self._outputs[key] = []

        expression = scope.expression
        if isinstance(expression, _SET_OPERATION_TYPES):
            # A recursive CTE's later branches reference this scope; the anchor
            # branch defines its columns, so expose those while the rest resolves.
            anchor = self._branch_outputs(expression.this)
            self._outputs[key] = _apply_alias_columns(expression, anchor)
            outputs = self._set_operation_outputs(expression)
        elif isinstance(expression, exp.Select):
            outputs = self._select_outputs(scope)
        else:
            self.complete = False
            outputs = []

        outputs = _apply_alias_columns(expression, outputs)
        self._outputs[key] = outputs
        return outputs

    def _resolve_in_source(self, source: exp.Table | Scope, name: str) -> _Resolution:
        if isinstance(source, Scope) and isinstance(source.expression, exp.Lateral):
            # A LATERAL VIEW alias: its columns come from a generator, not the schema.
            self.complete = False
            return _Resolution()
        if isinstance(source, exp.Table):
            table = self.table_for(source)
            if table is None or table.get_column(name) is None:
                return _Resolution(error=f"Unknown column: {name}")
            ref = (table.qualified_name.lower(), name)
            return _Resolution(sources=frozenset({ref}), base_ref=ref)

        matches = [output for output in self.outputs(source) if output.name == name]
        if not matches:
            return _Resolution(error=f"Unknown column: {name}")
        return _Resolution(sources=frozenset().union(*(output.sources for output in matches)))

    def _has_column(self, source: exp.Table | Scope, name: str) -> bool:
        if isinstance(source, exp.Table):
            table = self.table_for(source)
            return table is not None and table.get_column(name) is not None
        return any(output.name == name for output in self.outputs(source))

    def _select_outputs(self, scope: Scope) -> list[_Output]:
        own_columns = {id(column) for column in _own_columns(scope)}
        outputs: list[_Output] = []
        for projection in scope.expression.expressions:
            if _is_star(projection):
                for source in self.star_sources(scope, projection):
                    outputs.extend(self._source_outputs(source))
                continue

            sources: set[tuple[str, str]] = set()
            for column in projection.find_all(exp.Column):
                if id(column) not in own_columns or _is_star(column):
                    continue
                sources |= self.resolve(scope, column).sources
            for node in projection.find_all(*_QUERY_TYPES):
                child = self.scope_for(node)
                if child is not None:
                    for output in self.outputs(child):
                        sources |= output.sources
            outputs.append(
                _Output(
                    name=projection.alias_or_name.lower(),
                    sources=frozenset(sources),
                )
            )
        return outputs

    def _set_operation_outputs(self, expression: exp.Expression) -> list[_Output]:
        left = self._branch_outputs(expression.this)
        right = self._branch_outputs(expression.expression)
        merged = [
            _Output(name=lhs.name, sources=lhs.sources | rhs.sources)
            for lhs, rhs in zip(left, right)
        ]
        return merged + left[len(right):]

    def _branch_outputs(self, node: exp.Expression) -> list[_Output]:
        if isinstance(node, exp.Subquery):
            node = node.this
        scope = self.scope_for(node)
        if scope is not None:
            return self.outputs(scope)
        if isinstance(node, _SET_OPERATION_TYPES):
            return self._set_operation_outputs(node)
        self.complete = False
        return []

    def _source_outputs(self, source: exp.Table | Scope) -> list[_Output]:
        if isinstance(source, Scope):
            return self.outputs(source)
        table = self.table_for(source)
        if table is None:
            self.complete = False
            return []
        table_name = table.qualified_name.lower()
        return [
            _Output(name=column.name.lower(), sources=frozenset({(table_name, column.name.lower())}))
            for column in table.columns
        ]


def _lookup_chain(scope: Scope):
    """Yield the scope, then enclosing scopes a correlated subquery may reference."""
    current: Scope | None = scope
    while current is not None:
        yield current
        if current.scope_type not in (ScopeType.SUBQUERY, _SET_OPERATION_SCOPE):
            return
        current = current.parent


def _own_columns(scope: Scope) -> list[exp.Column]:
    """Columns written in this scope's own query, not in a nested subquery.

    sqlglot also lists a child subquery's unqualified columns on the parent scope
    (as possible correlated references); those are resolved in the child scope.
    """
    return [
        column
        for column in scope.columns
        if column.find_ancestor(*_QUERY_TYPES) is scope.expression
    ]


def _in_join_condition(scope: Scope, column: exp.Column) -> bool:
    join = column.find_ancestor(exp.Join)
    return (
        join is not None
        and join.parent is scope.expression
        and (join.args.get("kind") or "").upper() in ("SEMI", "ANTI")
    )


def _is_group_by_alias(scope: Scope, column: exp.Column, name: str) -> bool:
    """Whether an unqualified GROUP BY column names one of this SELECT's aliases."""
    group = column.find_ancestor(exp.Group)
    if group is None or group.parent is not scope.expression:
        return False
    return any(
        isinstance(projection, exp.Alias)
        and projection.alias.lower() == name
        for projection in scope.expression.expressions
    )


def _selected_sources(scope: Scope) -> dict[str, exp.Table | Scope]:
    return {
        name.lower(): source
        for name, (_, source) in scope.selected_sources.items()
    }


def _apply_alias_columns(expression: exp.Expression, outputs: list[_Output]) -> list[_Output]:
    # The leftmost branch of a set operation names its columns, so climb to the
    # alias that owns it (sqlglot scopes a recursive CTE reference to its anchor).
    node = expression
    while isinstance(node.parent, _SET_OPERATION_TYPES) and node.parent.this is node:
        node = node.parent
    parent = node.parent
    if not isinstance(parent, (exp.Subquery, exp.CTE)):
        return outputs
    alias = parent.args.get("alias")
    names = [column.name.lower() for column in alias.columns] if alias is not None else []
    if not names:
        return outputs
    return [
        _Output(name=names[index] if index < len(names) else output.name, sources=output.sources)
        for index, output in enumerate(outputs)
    ]


def _is_star(node: exp.Expression) -> bool:
    return isinstance(node, exp.Star) or (
        isinstance(node, exp.Column) and isinstance(node.this, exp.Star)
    )


def _direct_projection(node: exp.Expression, select: exp.Expression) -> bool:
    while isinstance(node.parent, (exp.Alias, exp.Paren)):
        node = node.parent
    return node.parent is select and node.arg_key == "expressions"


def _masked_column_used(
    expression: exp.Expression,
    scopes: list[Scope],
    resolver: _ScopeResolver,
    rules: dict[str, dict[str, str]],
) -> bool:
    def masked(sources: frozenset[tuple[str, str]]) -> bool:
        return any(column in rules.get(table, {}) for table, column in sources)

    if any(node.args.get("recursive") for node in expression.find_all(exp.With)):
        # Recursive references need a fixed point for complete column lineage.
        return True

    for scope in scopes:
        query = scope.expression
        outputs = resolver.outputs(scope)
        masked_outputs = {output.name for output in outputs if masked(output.sources)}
        for key in ("order", "group"):
            clause = query.args.get(key)
            if clause is None:
                continue
            for item in clause.expressions:
                value = item.this if isinstance(item, exp.Ordered) else item
                if isinstance(value, exp.Literal) and value.is_int:
                    index = int(value.this) - 1
                    if 0 <= index < len(outputs) and masked(outputs[index].sources):
                        return True

        if masked_outputs:
            if isinstance(query, _SET_OPERATION_TYPES) and (
                not isinstance(query, exp.Union) or query.args.get("distinct") is not False
            ):
                return True
            group = query.args.get("group")
            if query.args.get("distinct") or (group and group.args.get("all")):
                return True
            parent = query.parent
            if isinstance(parent, exp.Subquery) and not isinstance(parent.parent, (exp.From, exp.Join)):
                owner = parent.find_ancestor(*_QUERY_TYPES)
                if owner is not None and not _direct_projection(parent, owner):
                    return True

        if isinstance(query, exp.Select):
            for join in query.args.get("joins") or []:
                using = {identifier.name.lower() for identifier in join.args.get("using") or []}
                natural = (join.args.get("method") or "").upper() == "NATURAL"
                if using or natural:
                    for source in _selected_sources(scope).values():
                        for output in resolver._source_outputs(source):
                            if (natural or output.name in using) and masked(output.sources):
                                return True

        # sqlglot excludes some ORDER BY aliases from scope.columns. Walk the
        # local AST as well so they cannot bypass the projection restriction.
        for column in query.find_all(exp.Column):
            if column.find_ancestor(*_QUERY_TYPES) is not query or _direct_projection(column, query):
                continue
            if _is_star(column):
                return True
            aliases_visible = not isinstance(query, exp.Select) or not column.table
            if aliases_visible and column.name.lower() in masked_outputs:
                return True
            if isinstance(query, exp.Select) and masked(resolver.resolve(scope, column).sources):
                return True
    return False


def _output_masks(analysis: _QueryAnalysis) -> tuple[list[str | None], str | None]:
    rules = analysis.masking_rules
    if not rules:
        return [], None
    if not analysis.outputs_complete:
        return [], "Could not determine output columns for masking."

    masks: list[str | None] = []
    for output in analysis.outputs:
        modes = [rules[table][column] for table, column in output.sources if column in rules.get(table, {})]
        masks.append(min(modes, key=MASK_STRENGTH.__getitem__) if modes else None)
    return masks, None


def _lower_set(values: list[str]) -> set[str]:
    return {value.lower() for value in values}


def _apply_limit(expression: exp.Expression, max_rows: int, dialect: str) -> tuple[str, bool]:
    limit = expression.args.get("limit")
    current_limit = _limit_value(limit) if limit is not None else None
    # Only a plain non-negative integer literal within policy is kept; anything else
    # (LIMIT -1, expressions, subqueries, FETCH) is replaced so the cap cannot be evaded.
    if current_limit is not None and 0 <= current_limit <= max_rows:
        return expression.sql(dialect=dialect), False

    expression = expression.copy()
    expression.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
    return expression.sql(dialect=dialect), True


def _limit_value(limit: exp.Expression) -> int | None:
    if not isinstance(limit, exp.Limit):
        return None
    expression = limit.args.get("expression")
    if isinstance(expression, exp.Literal) and expression.is_number:
        try:
            return int(expression.this)
        except ValueError:
            return None
    return None


def _has_cartesian_join(expression: exp.Expression) -> bool:
    for select in expression.find_all(exp.Select):
        for join in select.args.get("joins") or []:
            if join.args.get("on") is None and join.args.get("using") is None:
                return True
    return False


def _fingerprint(sql: str) -> str:
    normalized = re.sub(r"\s+", " ", sql.strip().lower())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _max_risk(left: str, right: str) -> str:
    order = {"low": 0, "medium": 1, "high": 2, "critical": 3}
    return left if order[left] >= order[right] else right


def _highest_error_risk(checks: list[PolicyCheck]) -> str:
    risk = "low"
    for check in checks:
        if not check.passed:
            risk = _max_risk(risk, check.severity)
    return risk


def _access_policy_errors(
    column_refs: list[tuple[str, str]],
    star_tables: set[str],
    schema: DatabaseSchema,
    access_policy: AccessPolicy,
) -> list[str]:
    errors: list[str] = []
    blocked: dict[str, set[str]] = {}
    allowed: dict[str, set[str]] = {}
    for name in {table for table, _ in column_refs} | star_tables:
        table = schema.get_table(name)
        if table is None:
            continue
        keys = schema.policy_keys(table)
        for key, columns in access_policy.blocked_columns.items():
            if key.lower() in keys:
                blocked.setdefault(name, set()).update(_lower_set(columns))
        for key, columns in access_policy.allowed_columns.items():
            if key.lower() in keys:
                allowed.setdefault(name, _lower_set(columns)).intersection_update(_lower_set(columns))

    for table_name, column_name in column_refs:
        blocked_columns = blocked.get(table_name, set())
        if column_name in blocked_columns:
            errors.append(f"Column is blocked by access policy: {table_name}.{column_name}")
            continue

        allowed_columns = allowed.get(table_name)
        if allowed_columns is not None and column_name not in allowed_columns:
            errors.append(f"Column is not allowed by access policy: {table_name}.{column_name}")

    for table_name in sorted(star_tables):
        blocked_columns = blocked.get(table_name, set())
        if blocked_columns:
            column_name = min(blocked_columns)
            errors.append(f"Column is blocked by access policy: {table_name}.{column_name}")

        allowed_columns = allowed.get(table_name)
        table = schema.get_table(table_name)
        if allowed_columns is not None and table is not None:
            exposed_columns = {column.name.lower() for column in table.columns}
            disallowed_columns = sorted(exposed_columns - allowed_columns)
            if disallowed_columns:
                errors.append(
                    "Column is not allowed by access policy: "
                    f"{table_name}.{disallowed_columns[0]}"
                )

    return list(dict.fromkeys(errors))


def _blocked_column_summary(errors: list[str]) -> list[str]:
    blocked: list[str] = []
    for error in errors:
        if ": " in error:
            blocked.append(error.split(": ", 1)[1])
    return sorted(blocked)


def _apply_row_filters(
    expression: exp.Expression,
    analysis: _QueryAnalysis,
    schema: DatabaseSchema,
    row_filters: dict[str, str],
    dialect: str,
    attributes: dict | None = None,
) -> tuple[exp.Expression, list[str], dict]:
    """Replace every reference to a filtered table with a filtered derived table.

    Filtering the relation itself (rather than appending to the outer WHERE) applies
    the filter inside subqueries, CTEs, and set operations, cannot bind to a column
    of another table or a spoofed alias, and keeps outer-join semantics intact.

    ``:user.<name>`` in a filter becomes the bind parameter ``:qp_user_<name>``,
    whose value (the caller's attribute) is returned with the parameters; a
    filter naming an attribute the caller lacks is an error, so the query is refused.
    """
    filters = {table.lower(): filter_sql for table, filter_sql in row_filters.items() if filter_sql}
    attributes = attributes or {}
    parameters: dict = {}
    errors: list[str] = []
    conditions: dict[str, exp.Expression | None] = {}
    for node, table in analysis.base_tables:
        table_name = table.qualified_name.lower()
        namespace = schema.namespace(table)
        # Bind the relation that was authorized, independent of the connection's
        # current search path. SQLite's private connections use the main database.
        if namespace and (dialect != "sqlite" or table.schema_name or node.db):
            node.set("db", exp.to_identifier(namespace, quoted=True))
        if schema.is_foreign(table):
            node.set("catalog", exp.to_identifier(table.catalog, quoted=True))
        if node.name != table.name or (namespace and dialect != "sqlite" and table.name != table.name.lower()):
            node.set("this", exp.to_identifier(table.name, quoted=True))
        keys = schema.policy_keys(table)
        if table_name not in conditions:
            condition = None
            try:
                for key in sorted(keys & filters.keys()):
                    predicate = _parse_filter(filters[key], dialect, attributes, parameters)
                    condition = exp.and_(condition, predicate) if condition is not None else predicate
            except (sqlglot.errors.SqlglotError, _MissingAttribute) as exc:
                errors.append(f"Invalid row filter for {table_name}: {exc}")
                condition = None
            conditions[table_name] = condition
        condition = conditions[table_name]
        if condition is not None:
            node.replace(_filtered_relation(node, condition))
    return expression, errors, parameters


NO_POLICY_ERROR = "No access policy grants this caller the table:"
# Bind parameters carrying identity attributes: :qp_user_<attribute>.
PARAMETER_PREFIX = "qp_user_"
_USER_REFERENCE = re.compile(r":user\.([A-Za-z_][A-Za-z0-9_]*)\b")
_SENTINEL = re.compile(r"__qp_user_([A-Za-z_][A-Za-z0-9_]*)__")
# How sqlglot writes a named placeholder in each dialect (:name, %(name)s, @name, $name).
_RENDERED_PARAMETER = re.compile(rf"(?:%\(|[:@$])({PARAMETER_PREFIX}[A-Za-z0-9_]+)(?:\)s)?")


class _MissingAttribute(ValueError):
    pass


def _parse_filter(filter_sql: str, dialect: str, attributes: dict, parameters: dict) -> exp.Expression:
    """Parse a row filter, turning ``:user.<name>`` into a bind parameter for the caller's attribute."""
    text = _USER_REFERENCE.sub(lambda match: f"__qp_user_{match.group(1)}__", filter_sql)
    predicate = sqlglot.parse_one(text, into=exp.Condition, read=dialect)
    for column in list(predicate.find_all(exp.Column)):
        match = _SENTINEL.fullmatch(column.name) if not column.table else None
        if match is None:
            continue
        name = match.group(1)
        if name not in attributes:
            raise _MissingAttribute(f"identity attribute {name!r} is not set for this caller")
        parameters[f"{PARAMETER_PREFIX}{name}"] = attributes[name]
        column.replace(exp.Placeholder(this=f"{PARAMETER_PREFIX}{name}"))
    return predicate


def bind_style(sql: str) -> str:
    """Identity parameters as ``:name``, the bind style SQLAlchemy's ``text()`` reads, in every dialect."""
    return _RENDERED_PARAMETER.sub(lambda match: f":{match.group(1)}", sql)


def _filtered_relation(table: exp.Table, condition: exp.Expression) -> exp.Subquery:
    alias = table.args.get("alias")
    alias = alias.copy() if alias is not None else exp.TableAlias(this=table.this.copy())
    inner = table.copy()
    inner.set("alias", None)
    query = exp.select("*").from_(inner).where(condition.copy())
    return exp.Subquery(this=query, alias=alias)
