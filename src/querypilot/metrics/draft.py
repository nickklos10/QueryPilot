"""Draft metric definitions from the aggregations in approved verified queries.

``querypilot metrics init`` reads every approved entry, finds the aggregate
expressions its SELECT list computes (``SUM(invoices.amount_cents) / 100.0``),
and groups them by expression and table. Each group becomes a draft metric:
conditions every occurrence shares become its filters, the columns the queries
group or filter by become its dimensions, and a date or time dimension becomes
its time dimension. The drafts are for a person to review, never used as is.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify

from querypilot.core.types import DatabaseSchema, MetricDefinition
from querypilot.verified.store import VerifiedQuery

_SQLGLOT_DIALECTS = {"postgresql": "postgres", "mssql": "tsql", "mariadb": "mysql"}
_NAME = re.compile(r"[^a-z0-9]+")


@dataclass
class DraftMetric:
    name: str
    definition: MetricDefinition
    # How many approved queries computed this aggregation, and their questions.
    count: int
    questions: list[str] = field(default_factory=list)


@dataclass
class _Occurrence:
    expression: str
    table: str
    function: str
    column: str | None
    distinct: bool
    filters: set[str]
    dimensions: set[str]
    question: str


def draft_metrics(
    entries: Iterable[VerifiedQuery], schema: DatabaseSchema, *, limit: int = 10
) -> list[DraftMetric]:
    """Up to ``limit`` draft metrics, most frequent aggregation first."""
    groups: dict[tuple[str, str], list[_Occurrence]] = {}
    for entry in entries:
        if not entry.approved:
            continue
        for occurrence in _occurrences(entry, schema):
            groups.setdefault((occurrence.expression, occurrence.table), []).append(occurrence)

    ranked = sorted(groups.values(), key=lambda items: (-len(items), items[0].expression))
    drafts: list[DraftMetric] = []
    used: set[str] = set()
    for items in ranked[:limit]:
        first = items[0]
        shared = set.intersection(*(item.filters for item in items))
        dimensions: set[str] = set()
        for item in items:
            dimensions |= item.dimensions | {_filter_column(text) for text in item.filters - shared} - {None}
        ordered = sorted(dimensions)
        time_dimension = next((name for name in ordered if _is_temporal(name, schema)), None)
        name = _unique(_metric_name(first), used)
        questions = list(dict.fromkeys(item.question for item in items))
        drafts.append(
            DraftMetric(
                name=name,
                definition=MetricDefinition(
                    description=f"Drafted from {len(items)} verified quer{'y' if len(items) == 1 else 'ies'}",
                    sql=first.expression,
                    table=first.table,
                    filters=sorted(shared),
                    dimensions=ordered,
                    time_dimension=time_dimension,
                ),
                count=len(items),
                questions=questions[:3],
            )
        )
    return drafts


def render_yaml(drafts: list[DraftMetric], *, source_count: int) -> str:
    """The drafts as a ``metrics:`` section to review and paste into querypilot.yaml."""
    lines = [
        f"# Drafted by `querypilot metrics init` from {source_count} approved verified queries.",
        "# Review every metric (name, SQL, filters, dimensions) before adding it to querypilot.yaml.",
        "metrics:",
    ]
    if not drafts:
        lines.append("  {}")
    for draft in drafts:
        definition = draft.definition
        lines.append(f"  {draft.name}:")
        for question in draft.questions:
            lines.append(f"    # e.g. {json.dumps(question)}")
        lines.append(f"    description: {json.dumps(definition.description + ' (TODO: describe)')}")
        lines.append(f"    sql: {json.dumps(definition.sql)}")
        lines.append(f"    table: {definition.table}")
        if definition.filters:
            lines.append(f"    filters: [{', '.join(json.dumps(text) for text in definition.filters)}]")
        if definition.dimensions:
            lines.append(f"    dimensions: [{', '.join(definition.dimensions)}]")
        if definition.time_dimension:
            lines.append(f"    time_dimension: {definition.time_dimension}")
    return "\n".join(lines) + "\n"


def _occurrences(entry: VerifiedQuery, schema: DatabaseSchema) -> list[_Occurrence]:
    dialect = _SQLGLOT_DIALECTS.get(schema.dialect, schema.dialect)
    try:
        tree = sqlglot.parse_one(entry.sql, read=dialect)
        tree = qualify(tree, schema=_mapping(schema), dialect=dialect, validate_qualify_columns=False, identify=False)
    except Exception:  # noqa: BLE001 - skip SQL the drafter cannot read
        return []
    if not isinstance(tree, exp.Select) or tree.args.get("with"):
        return []
    aliases = {
        table.alias_or_name.lower(): table.name
        for table in tree.find_all(exp.Table)
        if table.find_ancestor(exp.Subquery) is None
    }
    if not aliases:
        return []

    def real(node: exp.Expression) -> exp.Expression:
        node = node.copy()
        for column in node.find_all(exp.Column):
            if column.table and column.table.lower() in aliases:
                column.set("table", exp.to_identifier(aliases[column.table.lower()]))
        return node

    conditions: set[str] = set()
    where = tree.args.get("where")
    if where is not None:
        for condition in where.this.flatten() if isinstance(where.this, exp.And) else [where.this]:
            if condition.find(exp.Subquery, exp.Select) is None:
                conditions.add(real(condition).sql(dialect=dialect))
    group = tree.args.get("group")
    dimensions = {
        real(column).sql(dialect=dialect)
        for node in (group.expressions if group else [])
        for column in ([node] if isinstance(node, exp.Column) else [])
    }

    occurrences = []
    for projection in tree.expressions:
        node = projection.this if isinstance(projection, exp.Alias) else projection
        aggregate = node.find(exp.AggFunc)
        if aggregate is None or node.find(exp.Window) is not None:
            continue
        expression = real(node)
        columns = [column for column in expression.find_all(exp.Column) if column.table]
        table = columns[0].table if columns else next(iter(aliases.values()))
        base_filters = {text for text in conditions if _filter_tables(text) <= {table.lower()}}
        inner = aggregate.this
        distinct = isinstance(inner, exp.Distinct)
        target = inner.expressions[0] if distinct and inner.expressions else inner
        occurrences.append(
            _Occurrence(
                expression=expression.sql(dialect=dialect),
                table=table,
                function=aggregate.key,
                column=target.name if isinstance(target, exp.Column) else None,
                distinct=distinct,
                filters=base_filters,
                dimensions=dimensions,
                question=entry.question,
            )
        )
    return occurrences


def _mapping(schema: DatabaseSchema) -> dict[str, dict[str, str]]:
    return {table.name: {column.name: column.type or "TEXT" for column in table.columns} for table in schema.tables}


def _filter_tables(text: str) -> set[str]:
    try:
        node = sqlglot.parse_one(text)
    except Exception:  # noqa: BLE001
        return {"?"}
    return {column.table.lower() for column in node.find_all(exp.Column) if column.table} or {"?"}


def _filter_column(text: str) -> str | None:
    try:
        node = sqlglot.parse_one(text)
    except Exception:  # noqa: BLE001
        return None
    columns = list(node.find_all(exp.Column))
    if len(columns) != 1 or not columns[0].table:
        return None
    return f"{columns[0].table}.{columns[0].name}"


def _is_temporal(name: str, schema: DatabaseSchema) -> bool:
    table_name, _, column_name = name.rpartition(".")
    table = schema.get_table(table_name) if table_name else None
    if table is None:
        return False
    for column in table.columns:
        if column.name.lower() == column_name.lower():
            upper = (column.type or "").upper()
            return "DATE" in upper or "TIME" in upper
    return False


def _metric_name(occurrence: _Occurrence) -> str:
    parts = [occurrence.function, "distinct" if occurrence.distinct else "", occurrence.column or occurrence.table]
    return _NAME.sub("_", "_".join(part for part in parts if part).lower()).strip("_") or "metric"


def _unique(name: str, used: set[str]) -> str:
    candidate, index = name, 2
    while candidate in used:
        candidate, index = f"{name}_{index}", index + 1
    used.add(candidate)
    return candidate
