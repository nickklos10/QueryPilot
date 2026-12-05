"""Compile a metric request into SQL for the target dialect.

A request names a metric, the dimensions to group by, filters on those
dimensions, an optional time grain and a limit. The compiler checks every name
against the metric's definition and the introspected schema, joins the
dimension tables by following foreign keys from the metric's table, and renders
one SELECT with sqlglot. It refuses a join that would repeat the metric table's
rows (a one-to-many step), since that would inflate the aggregate.

The compiled SQL is ordinary SQL: QueryPilot validates it and applies the access
policy exactly as it does for SQL a model wrote.
"""
from __future__ import annotations

import re
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from querypilot.core.types import (
    METRIC_FILTER_OPS,
    DatabaseSchema,
    MetricDefinition,
    MetricFilter,
    MetricRequest,
    TableSchema,
)

TIME_GRAINS = ("day", "week", "month", "quarter", "year")

_SQLGLOT_DIALECTS = {"postgresql": "postgres", "mssql": "tsql", "mariadb": "mysql"}
_NUMERIC_TYPE = re.compile(r"INT|NUM|DEC|REAL|FLOA|DOUB|MONEY|BIGINT|SMALLINT|TINYINT", re.IGNORECASE)
_IDENTIFIER = re.compile(r"[^A-Za-z0-9_]+")

# Time grains the generic DATE_TRUNC transpilation gets wrong or leaves invalid
# for a dialect; ``{c}`` is the column. Weeks start on Monday here.
_GRAIN_TEMPLATES: dict[str, dict[str, str]] = {
    "sqlite": {
        "day": "DATE({c})",
        "week": "DATE({c}, '-' || ((CAST(STRFTIME('%w', {c}) AS INTEGER) + 6) % 7) || ' days')",
        "month": "STRFTIME('%Y-%m-01', {c})",
        "quarter": (
            "STRFTIME('%Y', {c}) || '-' || "
            "PRINTF('%02d', ((CAST(STRFTIME('%m', {c}) AS INTEGER) - 1) / 3) * 3 + 1) || '-01'"
        ),
        "year": "STRFTIME('%Y-01-01', {c})",
    },
    "mysql": {
        "day": "DATE({c})",
        "week": "DATE_SUB(DATE({c}), INTERVAL WEEKDAY({c}) DAY)",
        "month": "DATE_FORMAT({c}, '%Y-%m-01')",
        "quarter": "MAKEDATE(YEAR({c}), 1) + INTERVAL (QUARTER({c}) - 1) QUARTER",
        "year": "MAKEDATE(YEAR({c}), 1)",
    },
    "oracle": {
        "day": "TRUNC({c}, 'DD')",
        "week": "TRUNC({c}, 'IW')",
        "month": "TRUNC({c}, 'MONTH')",
        "quarter": "TRUNC({c}, 'Q')",
        "year": "TRUNC({c}, 'YEAR')",
    },
    "hive": {
        "day": "TO_DATE({c})",
        "week": "DATE_SUB(TO_DATE({c}), PMOD(DATEDIFF(TO_DATE({c}), '1900-01-01'), 7))",
        "month": "TRUNC({c}, 'MM')",
        "quarter": "TRUNC({c}, 'Q')",
        "year": "TRUNC({c}, 'YYYY')",
    },
}


class MetricError(ValueError):
    """A metric request that cannot be compiled; the message says what to change."""


@dataclass(frozen=True)
class CompiledMetric:
    name: str
    sql: str
    tables: list[str]


@dataclass(frozen=True)
class _Column:
    table: TableSchema
    name: str
    type: str

    @property
    def key(self) -> str:
        return f"{self.table.name}.{self.name}".lower()


def compile_metric(
    request: MetricRequest,
    metrics: Mapping[str, MetricDefinition],
    schema: DatabaseSchema,
    *,
    max_rows: int | None = None,
) -> CompiledMetric:
    """The SQL answering ``request``; raises ``MetricError`` naming what is wrong."""
    definition = _lookup(metrics, request.name)
    dialect = _SQLGLOT_DIALECTS.get(schema.dialect, schema.dialect)
    base = _table(schema, definition.table, f"metric {request.name!r}")

    allowed = {name.lower(): name for name in definition.dimensions}
    if definition.time_dimension:
        allowed.setdefault(definition.time_dimension.lower(), definition.time_dimension)

    def dimension(name: str) -> _Column:
        resolved = _resolve_dimension(name, allowed, request.name)
        return _column(schema, resolved, base)

    group_by = [dimension(name) for name in dict.fromkeys(request.dimensions)]
    time_column: _Column | None = None
    if request.time_grain is not None:
        grain = request.time_grain.lower()
        if grain not in TIME_GRAINS:
            raise MetricError(f"Unknown time_grain {request.time_grain!r}; use one of {', '.join(TIME_GRAINS)}.")
        if not definition.time_dimension:
            raise MetricError(f"Metric {request.name!r} has no time_dimension, so it has no time_grain.")
        time_column = _column(schema, definition.time_dimension, base)
        group_by = [column for column in group_by if column.key != time_column.key]
    filters = [(dimension(item.dimension), item) for item in request.filters]

    metric_sql = _parse(definition.sql, dialect, f"metric {request.name!r} sql")
    fixed_filters = [_parse(text, dialect, f"metric {request.name!r} filter") for text in definition.filters]

    needed = {base.name.lower(): base}
    for column in [*group_by, *([time_column] if time_column else []), *(c for c, _ in filters)]:
        needed.setdefault(column.table.name.lower(), column.table)
    for node in [metric_sql, *fixed_filters]:
        for column in node.find_all(exp.Column):
            if column.table:
                table = _table(schema, column.table, f"metric {request.name!r}")
                needed.setdefault(table.name.lower(), table)
    joins = _join_path(schema, base, [t for key, t in needed.items() if key != base.name.lower()])

    select: list[exp.Expression] = []
    group_nodes: list[exp.Expression] = []
    aliases = _aliases(group_by, time_column, request.time_grain)
    if time_column is not None:
        grain_node = _time_grain(time_column, request.time_grain.lower(), dialect)  # type: ignore[union-attr]
        select.append(exp.alias_(grain_node, aliases[time_column.key], quoted=False))
        group_nodes.append(grain_node.copy())
    for column in group_by:
        node = _column_node(column)
        select.append(exp.alias_(node, aliases[column.key]) if aliases[column.key] != column.name else node)
        group_nodes.append(node.copy())
    metric_alias = _IDENTIFIER.sub("_", request.name).strip("_") or "value"
    select.append(exp.alias_(metric_sql, metric_alias))

    query = exp.select(*select).from_(_table_node(base))
    for table, condition in joins:
        query = query.join(_table_node(table), on=condition, join_type="LEFT")
    conditions = [*fixed_filters, *(_filter_condition(column, item) for column, item in filters)]
    if conditions:
        query = query.where(exp.and_(*conditions))
    if group_nodes:
        query = query.group_by(*group_nodes)
    if time_column is not None:
        query = query.order_by(exp.Ordered(this=exp.column(aliases[time_column.key])))
    elif group_by:
        query = query.order_by(exp.Ordered(this=exp.column(metric_alias), desc=True))
    limit = request.limit
    if limit is not None and max_rows is not None:
        limit = min(limit, max_rows)
    if limit is not None:
        query = query.limit(limit)
    try:
        sql = query.sql(dialect=dialect)
    except Exception as exc:
        raise MetricError(f"Could not render metric {request.name!r} for {schema.dialect}: {exc}") from exc
    return CompiledMetric(name=request.name, sql=sql, tables=[table.qualified_name for table in needed.values()])


def metric_tables(definition: MetricDefinition) -> set[str]:
    """Every table a metric definition names (its table, dimensions and qualified columns)."""
    tables = {definition.table.lower()}
    for name in [*definition.dimensions, *([definition.time_dimension] if definition.time_dimension else [])]:
        if "." in name:
            tables.add(name.rsplit(".", 1)[0].lower())
    for text in [definition.sql, *definition.filters]:
        try:
            tree = sqlglot.parse_one(text)
        except Exception:  # noqa: BLE001 - checked again at compile time
            tree = None
        if tree is not None:
            tables.update(column.table.lower() for column in tree.find_all(exp.Column) if column.table)
    return tables


# --------------------------------------------------------------------- names


def _lookup(metrics: Mapping[str, MetricDefinition], name: str) -> MetricDefinition:
    for key, definition in metrics.items():
        if key.lower() == name.lower():
            return definition
    available = ", ".join(sorted(metrics)) or "none"
    raise MetricError(f"Unknown metric {name!r}; available metrics: {available}.")


def _resolve_dimension(name: str, allowed: dict[str, str], metric: str) -> str:
    lowered = name.strip().lower()
    if lowered in allowed:
        return allowed[lowered]
    suffix = [value for key, value in allowed.items() if key.rsplit(".", 1)[-1] == lowered]
    if len(suffix) == 1:
        return suffix[0]
    options = ", ".join(allowed.values()) or "none"
    raise MetricError(f"Metric {metric!r} has no dimension {name!r}; its dimensions are: {options}.")


def _table(schema: DatabaseSchema, name: str, context: str) -> TableSchema:
    table = schema.get_table(name)
    if table is None:
        raise MetricError(f"Table {name!r} in {context} is not in the schema you can query.")
    return table


def _column(schema: DatabaseSchema, name: str, base: TableSchema) -> _Column:
    table_name, _, column_name = name.rpartition(".")
    table = _table(schema, table_name, f"dimension {name!r}") if table_name else base
    for column in table.columns:
        if column.name.lower() == column_name.lower():
            return _Column(table=table, name=column.name, type=column.type or "")
    raise MetricError(f"Column {name!r} is not in table {table.qualified_name}.")


def _aliases(group_by: list[_Column], time_column: _Column | None, grain: str | None) -> dict[str, str]:
    counts: dict[str, int] = {}
    for column in group_by:
        counts[column.name.lower()] = counts.get(column.name.lower(), 0) + 1
    aliases = {
        column.key: column.name if counts[column.name.lower()] == 1 else f"{column.table.name}_{column.name}"
        for column in group_by
    }
    if time_column is not None and grain is not None:
        aliases[time_column.key] = f"{time_column.name}_{grain.lower()}"
    return aliases


# --------------------------------------------------------------------- joins


def _join_path(
    schema: DatabaseSchema, base: TableSchema, targets: list[TableSchema]
) -> list[tuple[TableSchema, exp.Expression]]:
    """LEFT JOINs from ``base`` to every target along many-to-one foreign keys."""
    edges = _edges(schema)
    joined: dict[str, TableSchema] = {base.name.lower(): base}
    joins: list[tuple[TableSchema, exp.Expression]] = []
    for target in targets:
        if target.name.lower() in joined:
            continue
        path = _shortest_path(edges, base.name.lower(), target.name.lower())
        if path is None:
            raise MetricError(
                f"No foreign-key path joins {target.qualified_name} to {base.qualified_name}; "
                "add the foreign key or use a dimension on a joined table."
            )
        for edge in path:
            if not edge.many_to_one:
                raise MetricError(
                    f"Joining {edge.to_table.qualified_name} from {edge.from_table.qualified_name} would "
                    f"repeat rows of {edge.from_table.qualified_name} (one-to-many), so the metric "
                    "would be counted more than once."
                )
            if edge.to_table.name.lower() in joined:
                continue
            joined[edge.to_table.name.lower()] = edge.to_table
            joins.append((edge.to_table, edge.condition))
    return joins


@dataclass(frozen=True)
class _Edge:
    from_table: TableSchema
    to_table: TableSchema
    pairs: tuple[tuple[str, str], ...]
    # True when from_table holds the foreign key (each of its rows matches at most one row).
    many_to_one: bool

    @property
    def condition(self) -> exp.Expression:
        return exp.and_(
            *(
                exp.EQ(
                    this=exp.column(left, table=self.from_table.name),
                    expression=exp.column(right, table=self.to_table.name),
                )
                for left, right in self.pairs
            )
        )


def _edges(schema: DatabaseSchema) -> dict[str, list[_Edge]]:
    edges: dict[str, list[_Edge]] = {}
    for table in schema.tables:
        for key in table.foreign_keys:
            target = schema.foreign_key_target(table, key)
            if target is None or len(key.columns) != len(key.referred_columns):
                continue
            pairs = tuple(zip(key.columns, key.referred_columns, strict=True))
            edges.setdefault(table.name.lower(), []).append(_Edge(table, target, pairs, True))
            reverse = tuple((right, left) for left, right in pairs)
            edges.setdefault(target.name.lower(), []).append(_Edge(target, table, reverse, False))
    return edges


def _shortest_path(edges: dict[str, list[_Edge]], start: str, goal: str) -> list[_Edge] | None:
    queue: deque[tuple[str, list[_Edge]]] = deque([(start, [])])
    seen = {start}
    while queue:
        node, path = queue.popleft()
        # Many-to-one steps first, so a safe path wins over an equally short fan-out.
        for edge in sorted(edges.get(node, []), key=lambda e: not e.many_to_one):
            name = edge.to_table.name.lower()
            if name in seen:
                continue
            if name == goal:
                return [*path, edge]
            seen.add(name)
            queue.append((name, [*path, edge]))
    return None


# --------------------------------------------------------------------- rendering


def _parse(text: str, dialect: str, context: str) -> exp.Expression:
    try:
        node = sqlglot.parse_one(text, read=dialect)
    except Exception as exc:
        raise MetricError(f"Could not parse {context}: {exc}") from exc
    if node is None or isinstance(node, exp.Query):
        raise MetricError(f"The {context} must be an expression, not a query.")
    return node


def _table_node(table: TableSchema) -> exp.Table:
    return exp.table_(table.name, db=table.schema_name, catalog=table.catalog)


def _column_node(column: _Column) -> exp.Column:
    return exp.column(column.name, table=column.table.name)


def _time_grain(column: _Column, grain: str, dialect: str) -> exp.Expression:
    column_sql = _column_node(column).sql(dialect=dialect)
    template = _GRAIN_TEMPLATES.get(dialect, {}).get(grain)
    if template is None and dialect == "bigquery" and _is_date(column.type):
        template = f"DATE_TRUNC({{c}}, {grain.upper()})"
    if template is not None:
        return sqlglot.parse_one(template.format(c=column_sql), read=dialect)
    truncated = sqlglot.parse_one(f"DATE_TRUNC('{grain}', x)", read="postgres")
    placeholder = next(truncated.find_all(exp.Column))
    placeholder.replace(_column_node(column))
    return truncated


def _is_date(type_name: str) -> bool:
    upper = type_name.upper()
    return "DATE" in upper and "TIME" not in upper


def _filter_condition(column: _Column, item: MetricFilter) -> exp.Expression:
    op = " ".join(item.op.lower().split())
    if op == "<>":
        op = "!="
    if op not in METRIC_FILTER_OPS:
        raise MetricError(f"Unknown filter op {item.op!r}; use one of {', '.join(METRIC_FILTER_OPS)}.")
    target = _column_node(column)
    values = [_literal(value, column) for value in item.values]
    if op in {"is null", "is not null"}:
        if values:
            raise MetricError(f"Filter op {op!r} on {column.key} takes no values.")
        node: exp.Expression = exp.Is(this=target, expression=exp.Null())
        return exp.Not(this=node) if op == "is not null" else node
    if op in {"in", "not in"}:
        if not values:
            raise MetricError(f"Filter op {op!r} on {column.key} needs at least one value.")
        node = exp.In(this=target, expressions=values)
        return exp.Not(this=node) if op == "not in" else node
    if op == "between":
        if len(values) != 2:
            raise MetricError(f"Filter op 'between' on {column.key} needs exactly two values.")
        return exp.Between(this=target, low=values[0], high=values[1])
    if len(values) != 1:
        raise MetricError(f"Filter op {op!r} on {column.key} needs exactly one value.")
    comparisons = {"=": exp.EQ, "!=": exp.NEQ, ">": exp.GT, ">=": exp.GTE, "<": exp.LT, "<=": exp.LTE}
    return comparisons[op](this=target, expression=values[0])


def _literal(value: str | float, column: _Column) -> exp.Expression:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, int | float):
        return exp.Literal.number(value)
    if _NUMERIC_TYPE.search(column.type or ""):
        try:
            float(value)
        except ValueError:
            pass
        else:
            return exp.Literal.number(value.strip())
    return exp.Literal.string(value)
