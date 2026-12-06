"""Check an agent's SQL before the query tool runs it.

The guard validates column and table references with ``SQLValidator`` against
the schema cache and returns "did you mean" feedback, so the agent fixes a bad
column without a round trip to the warehouse. It only judges queries whose
datasets are all cached; anything it cannot parse or resolve is allowed
(fail open), because a guard that blocks valid SQL costs more than it saves.
It can also require a row cap (a LIMIT, or the tool's own row-limit input) and
named columns instead of ``SELECT *`` on cached datasets wider than a threshold.

With a ``fetcher`` (``trace.foundry_api``, from ``FOUNDRY_HOST``/``FOUNDRY_TOKEN``)
the guard fetches the schema of a dataset the cache does not know before judging
the query, and refetches a cached schema before blocking on it unless it was
fetched in the last few minutes: a rebuilt dataset gains columns, and a stale
entry must not block a valid query. In the ``foundry`` dialect (Ontology SQL) it
also denies functions the engine rejects (``trace.foundry_sql``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

import sqlglot
from sqlglot import exp

from querypilot.core.config import QueryPilotConfig, SafetyPolicy
from querypilot.core.types import ColumnSchema, DatabaseSchema, TableSchema
from querypilot.trace.classify import GUARD_PREFIX
from querypilot.trace.foundry_sql import FOUNDRY_DIALECT, ontology_sql_problems
from querypilot.trace.schema_cache import (
    FOUNDRY_RID,
    CachedDataset,
    SchemaCache,
    table_ref_name,
    table_refs,
)
from querypilot.validation.feedback import repair_hints
from querypilot.validation.validator import SQLValidator, non_readonly_operation

ALLOW = "allow"
DENY = "deny"

_RESOLUTION_ERRORS = ("Unknown column:", "Ambiguous column:", "Unknown table qualifier:")

# A cached schema fetched from the API this recently is trusted without a refetch.
REFETCH_AFTER_SECONDS = 300.0
# A ref the API could not fetch is not retried for this long.
FAILURE_RETRY_SECONDS = 900.0


class SchemaFetcher(Protocol):
    def fetch(self, ref: str) -> CachedDataset | None: ...


@dataclass
class GuardDecision:
    action: str = ALLOW
    reason: str | None = None
    # "schema" (unknown column/table), "star" (SELECT * on a wide dataset),
    # "limit" (no row cap), "schema_required", "ontology_sql" (a function
    # Ontology SQL rejects).
    rule: str | None = None
    # SQL with a LIMIT added, for callers that rewrite instead of denying.
    limited_sql: str | None = None
    # True when every referenced dataset was in the cache, so columns were checked.
    checked_columns: bool = False
    tables: list[str] = field(default_factory=list)
    # The query rewritten so Ontology SQL accepts it (IF() as CASE WHEN).
    rewritten_sql: str | None = None
    # Schemas fetched from the API while deciding; the cache changed and should be saved.
    fetched: list[str] = field(default_factory=list)
    cache_changed: bool = False

    @property
    def denied(self) -> bool:
        return self.action == DENY


# Statements a read-only check lets through besides queries.
_READ_COMMANDS = frozenset({"SHOW", "DESCRIBE", "DESC"})


def read_only_problem(sql: str, dialect: str) -> str | None:
    """Why ``sql`` is not a single read-only statement, or None when it is.

    For tools that can also write. Anything QueryPilot cannot parse counts as a
    problem: the check fails closed.
    """
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except (sqlglot.errors.SqlglotError, ValueError):
        return "QueryPilot could not parse it, so it can't confirm the statement only reads"
    if len(statements) != 1:
        return "it is more than one statement" if statements else "it is empty"
    statement = statements[0]
    if isinstance(statement, exp.Describe) or type(statement).__name__ == "Show":
        return None
    if isinstance(statement, exp.Command):
        return None if statement.name.upper() in _READ_COMMANDS else f"it runs {statement.name.upper()}"
    if not isinstance(statement, exp.Select | exp.Union | exp.Intersect | exp.Except):
        return f"it runs {type(statement).__name__.upper()}"
    operation = non_readonly_operation(statement)
    return f"it contains {operation}" if operation else None


def guard_sql(
    sql: str,
    cache: SchemaCache,
    *,
    dialect: str = "spark",
    read_only: bool = False,
    max_rows: int | None = None,
    tool_row_limit: int | None = None,
    require_schema: bool = False,
    schema_tool_hint: str = "the schema tool",
    max_star_columns: int | None = None,
    fetcher: SchemaFetcher | None = None,
    refetch_after: float = REFETCH_AFTER_SECONDS,
) -> GuardDecision:
    stripped = sql.strip().rstrip(";").strip()
    if read_only:
        problem = read_only_problem(stripped, dialect)
        if problem:
            return GuardDecision(
                action=DENY,
                rule="read_only",
                reason=_message(
                    [
                        (f"This tool can write data, so only one read-only statement (SELECT, SHOW or "
                        f"DESCRIBE) may go through it, and {problem}.")
                    ]
                ),
            )
    try:
        expression = sqlglot.parse_one(stripped, read=dialect)
    except (sqlglot.errors.SqlglotError, ValueError):
        # The engine's parser is the authority on syntax; ours may lag its dialect.
        return GuardDecision()
    if expression is None:
        return GuardDecision()

    refs = table_refs(expression)
    names = list(dict.fromkeys(table_ref_name(ref) for ref in refs))
    decision = GuardDecision(tables=names)

    # Transaction-pinned refs (ri.foundry.main.transaction...@branch.ri...) are valid; only
    # check names that claim to be a bare dataset RID.
    malformed = [
        name for name in names if name.startswith("ri.foundry.main.dataset.") and not FOUNDRY_RID.fullmatch(name)
    ]
    if malformed:
        decision.action, decision.rule = DENY, "schema"
        decision.reason = _message(
            [f"`{name}` is not a valid dataset RID (expected ri.foundry.main.dataset.<uuid>)." for name in malformed]
            + _close_rids(malformed, cache)
        )
        return decision

    datasets = {name: cache.lookup(name) for name in names}
    missing = [name for name, dataset in datasets.items() if dataset is None]
    if missing and fetcher is not None:
        for name in missing:
            if _fetchable(name) and not cache.recently_failed(name, FAILURE_RETRY_SECONDS):
                _fetch_into(cache, fetcher, name, decision)
        datasets = {name: cache.lookup(name) for name in names}
        missing = [name for name, dataset in datasets.items() if dataset is None]
    if missing and require_schema:
        decision.action, decision.rule = DENY, "schema_required"
        decision.reason = _message(
            [
                ("Fetch the schema before querying: call "
                f"{schema_tool_hint} for {', '.join(f'`{name}`' for name in missing)}, "
                "then write the query with the real column names.")
            ]
        )
        return decision

    if names and not missing:
        decision.checked_columns = True
        problems = _column_problems(expression, refs, datasets, dialect) or _epoch_misuse(expression, datasets)
        if problems and fetcher is not None:
            # Refetch before blocking: the dataset may have been rebuilt since it was cached.
            refreshed = False
            for dataset in {id(d): d for d in datasets.values() if d is not None}.values():
                ref = _fetch_ref(dataset)
                if (
                    ref
                    and not dataset.fetched_within(refetch_after)
                    and not cache.recently_failed(ref, FAILURE_RETRY_SECONDS)
                ):
                    refreshed |= _fetch_into(cache, fetcher, ref, decision, path=dataset.path)
            if refreshed:
                datasets = {name: cache.lookup(name) for name in names}
                if all(datasets.values()):
                    problems = _column_problems(expression, refs, datasets, dialect) or _epoch_misuse(
                        expression, datasets
                    )
        if problems:
            decision.action, decision.rule = DENY, "schema"
            decision.reason = _message(problems)
            return decision

    if dialect == FOUNDRY_DIALECT:
        problems, rewritten = ontology_sql_problems(stripped, expression)
        if problems:
            decision.action, decision.rule = DENY, "ontology_sql"
            decision.rewritten_sql = rewritten
            decision.reason = _message(problems)
            return decision

    problems = _wide_star_problems(expression, datasets, max_star_columns) if max_star_columns else []
    if problems:
        decision.rule = "star"
    if max_rows is not None and not _row_capped(expression, max_rows, tool_row_limit):
        decision.limited_sql = _with_limit(stripped, expression, max_rows, dialect)
        decision.rule = decision.rule or "limit"
        problems.append(
            f"Queries must return at most {max_rows} rows: add `LIMIT {max_rows}` "
            "(or a smaller one), or aggregate. Large results overflow the context window."
        )
    if problems:
        # One reply for both rules, so the agent fixes the query in a single retry.
        decision.action = DENY
        decision.reason = _message(problems)
    return decision


def _fetchable(ref: str) -> bool:
    return bool(FOUNDRY_RID.fullmatch(ref)) or ref.startswith("/")


def _fetch_ref(dataset: CachedDataset) -> str | None:
    if FOUNDRY_RID.fullmatch(dataset.key):
        return dataset.key
    if dataset.path and dataset.path.startswith("/"):
        return dataset.path
    return None


def _fetch_into(
    cache: SchemaCache, fetcher: SchemaFetcher, ref: str, decision: GuardDecision, *, path: str | None = None
) -> bool:
    """Fetch ``ref`` into the cache; a failure is remembered so it is not retried at once."""
    try:
        fetched = fetcher.fetch(ref)
    except Exception:  # noqa: BLE001 - the guard fails open
        fetched = None
    if fetched is None:
        if not getattr(fetcher, "skipped", False):
            # Out of time is not a failure of this ref; it is tried on the next call.
            cache.record_failure(ref)
            decision.cache_changed = True
        return False
    decision.cache_changed = True
    if fetched.path is None:
        fetched.path = path or (ref if ref.startswith("/") else None)
    cache.add(fetched)
    decision.fetched.append(fetched.key)
    return True


_STAR_COLUMN_EXAMPLES = 12


def _wide_star_problems(
    expression: exp.Expression, datasets: dict[str, CachedDataset | None], max_columns: int
) -> list[str]:
    """``SELECT *`` (or ``t.*``) read straight from a cached dataset wider than ``max_columns``."""
    problems: list[str] = []
    for select in expression.find_all(exp.Select):
        sources = {
            (table.alias_or_name or "").lower(): table
            for table in select.find_all(exp.Table)
            if table.find_ancestor(exp.Select) is select
        }
        for projection in select.expressions:
            if isinstance(projection, exp.Star):
                tables = list(sources.values())
            elif isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
                table = sources.get(projection.table.lower())
                tables = [table] if table is not None else []
            else:
                continue
            for table in tables:
                name = table_ref_name(table)
                dataset = datasets.get(name)
                if dataset is None or len(dataset.columns) <= max_columns:
                    continue
                shown = ", ".join(f"`{c.name}`" for c in dataset.columns[:_STAR_COLUMN_EXAMPLES])
                more = len(dataset.columns) - _STAR_COLUMN_EXAMPLES
                message = (
                    f"`SELECT *` on `{dataset.display_name}` returns all {len(dataset.columns)} columns, "
                    f"which overflows the context window. Name only the columns you need; it has "
                    f"{shown}" + (f" and {more} more" if more > 0 else "") + "."
                )
                if message not in problems:
                    problems.append(message)
    return problems


def _column_problems(
    expression: exp.Expression,
    refs: list[exp.Table],
    datasets: dict[str, CachedDataset | None],
    dialect: str,
) -> list[str]:
    aliases = _aliases(datasets)
    renamed = expression.copy()
    for table in table_refs(renamed):
        alias = aliases[table_ref_name(table)]
        table.set("this", exp.to_identifier(alias))
        table.set("db", None)
        table.set("catalog", None)
    schema = DatabaseSchema(
        dialect=dialect,
        tables=[
            TableSchema(
                name=aliases[name],
                columns=[ColumnSchema(name=c.name, type=c.type, comment=c.description or None) for c in ds.columns],
            )
            for name, ds in datasets.items()
            if ds is not None
        ],
    )
    config = QueryPilotConfig(
        dialect=dialect,
        max_rows=1_000_000,
        safety_policy=SafetyPolicy(reject_cartesian_joins=False, blocked_functions=[], warn_on_select_star=False),
    )
    renamed_sql = renamed.sql(dialect=dialect)
    try:
        result = SQLValidator(config).validate(renamed_sql, schema)
    except Exception:  # noqa: BLE001 - fail open on validator crashes
        return []
    # Spark resolves `struct_col.field` and backticked names containing dots; the
    # validator reads both as table.column, so those references are not judged.
    value_aliases = {alias.alias.lower() for alias in expression.find_all(exp.Alias) if alias.alias}
    dotted = any("." in ident.name for col in expression.find_all(exp.Column) for ident in col.parts)
    if dotted:
        return []
    errors = [
        error
        for error in result.errors
        if error.startswith(_RESOLUTION_ERRORS)
        and not (
            error.startswith("Unknown table qualifier:")
            and error.split(":", 1)[1].strip().lower() in value_aliases | _column_names(datasets)
        )
    ]
    if not errors:
        return []
    hints = repair_hints(errors, schema, renamed_sql) or errors
    legend = [
        f"{aliases[name]} = `{name}`" + (f" ({ds.path})" if ds and ds.path and ds.path != name else "")
        for name, ds in datasets.items()
        if aliases[name] != name
    ]
    if legend:
        hints.append("Dataset names above: " + "; ".join(legend) + ".")
    return hints


def _column_names(datasets: dict[str, CachedDataset | None]) -> set[str]:
    return {column.name.lower() for dataset in datasets.values() if dataset for column in dataset.columns}


_DATE_TYPES = ("DATE", "TIMESTAMP")
_ARITHMETIC_OR_COMPARISON = (exp.Div, exp.Mul, exp.Add, exp.Sub, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ)


def _epoch_misuse(expression: exp.Expression, datasets: dict[str, CachedDataset | None]) -> list[str]:
    """DATE/TIMESTAMP columns used as epoch milliseconds (``Report_Date / 1000``)."""
    types: dict[str, str] = {}
    for dataset in datasets.values():
        for column in dataset.columns if dataset else []:
            types.setdefault(column.name.lower(), column.type.upper())
    problems: list[str] = []
    for node in expression.find_all(*_ARITHMETIC_OR_COMPARISON):
        left, right = node.left, node.right
        for column, other in ((left, right), (right, left)):
            if not isinstance(column, exp.Column):
                continue
            column_type = types.get(column.name.lower(), "")
            if not column_type.startswith(_DATE_TYPES) or not _epoch_like(other):
                continue
            message = (
                f"`{column.name}` is a {column_type} column, not epoch milliseconds: "
                f"`{node.sql()}` fails with a type mismatch. Compare it with a literal like "
                f"DATE '2026-01-01' or use date functions (year(), date_trunc(), datediff())."
            )
            if message not in problems:
                problems.append(message)
    return problems


def _epoch_like(node: exp.Expression) -> bool:
    numbers = [node] if isinstance(node, exp.Literal) else list(node.find_all(exp.Literal))
    for literal in numbers:
        if not literal.is_number:
            continue
        try:
            value = abs(float(literal.this))
        except ValueError:
            continue
        # 1000 (ms <-> s), 86400000 (ms per day), or a 13-digit epoch-ms timestamp.
        if value in (1000, 86_400_000) or value >= 1e11:
            return True
    return False


def _aliases(datasets: dict[str, CachedDataset | None]) -> dict[str, str]:
    out: dict[str, str] = {}
    used: set[str] = set()
    for name, dataset in datasets.items():
        base = dataset.display_name if dataset else name
        if not base.startswith("ri.") and "." in base:
            base = base.rsplit(".", 1)[-1].strip("`")  # catalog.schema.table -> table
        alias = re.sub(r"\W+", "_", base).strip("_") or "dataset"
        if alias[0].isdigit():
            alias = f"d_{alias}"
        candidate, n = alias, 2
        while candidate.lower() in used:
            candidate, n = f"{alias}_{n}", n + 1
        used.add(candidate.lower())
        out[name] = candidate
    return out


def _close_rids(names: list[str], cache: SchemaCache) -> list[str]:
    import difflib

    known = [key for key in cache.datasets if key.startswith("ri.")]
    out = []
    for name in names:
        close = difflib.get_close_matches(name, known, n=2, cutoff=0.8)
        if close:
            out.append(f"Did you mean {', '.join(f'`{c}`' for c in close)}?")
    return out


def _row_capped(expression: exp.Expression, max_rows: int, tool_row_limit: int | None) -> bool:
    if tool_row_limit is not None and 0 < tool_row_limit <= max_rows:
        return True
    limit = expression.args.get("limit")
    value = limit.args.get("expression") if isinstance(limit, exp.Limit) else None
    if isinstance(value, exp.Literal) and value.is_number:
        try:
            return 0 <= int(value.this) <= max_rows
        except ValueError:
            return False
    # An aggregate without GROUP BY returns one row.
    if isinstance(expression, exp.Select) and not expression.args.get("group"):
        projections = expression.expressions
        return bool(projections) and all(p.find(exp.AggFunc) is not None for p in projections)
    return False


def _with_limit(stripped: str, expression: exp.Expression, max_rows: int, dialect: str) -> str:
    if expression.args.get("limit") is None and "--" not in stripped:
        return f"{stripped}\nLIMIT {max_rows}"
    capped = expression.copy()
    capped.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
    return capped.sql(dialect=dialect)


def _message(lines: list[str]) -> str:
    body = "\n".join(f"- {line}" for line in lines)
    return f"{GUARD_PREFIX} blocked this query before it ran:\n{body}\nFix the SQL and call the tool again."
