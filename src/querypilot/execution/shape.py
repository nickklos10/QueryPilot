"""Result-shape checks: answers that ran but look wrong.

A query can validate, run and return rows and still be wrong in ways the
database never reports. These checks catch three common ones:

* every value in a column is NULL (a join that matched nothing, the wrong
  column, or an aggregate over no rows);
* exact duplicate rows when the question asks for one row per item ("each",
  "every", "per"), the usual sign of a join fanning out;
* more rows than the largest table the query reads (a join multiplying rows).
  Only checked for plain joins (no aggregation, GROUP BY or DISTINCT), and only
  when the table sizes are known.

``QueryPilot`` treats a flagged result like an empty one: the model gets one
review with the issues, the cascade escalates on the ``shape`` trigger, and the
flagged result is kept as a fallback answer. Voting samples with a flagged
result do not vote.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

import sqlglot
from sqlglot import exp

from querypilot.generation.voting import result_fingerprint

SHAPE_FEEDBACK = (
    "The query ran, but its result looks wrong. Check the joins, filters and columns "
    "against the question; if the result is right, return the same SQL."
)

_ONE_PER_ITEM = re.compile(r"\b(each|every|per)\b", re.IGNORECASE)
_SQLGLOT_DIALECTS = {"postgresql": "postgres", "mssql": "tsql", "mariadb": "mysql"}


def shape_issues(
    question: str,
    sql: str,
    rows: Sequence[dict[str, Any]],
    *,
    dialect: str,
    table_rows: Callable[[str], int | None] | None = None,
) -> list[str]:
    """What looks wrong with ``rows`` as an answer to ``question``; empty when nothing does."""
    if not rows:
        return []
    issues: list[str] = []
    columns = list(rows[0])
    null_columns = [column for column in columns if all(row.get(column) is None for row in rows)]
    if null_columns:
        names = ", ".join(null_columns)
        issues.append(
            f"Column{'s' if len(null_columns) > 1 else ''} {names} {'are' if len(null_columns) > 1 else 'is'} "
            "NULL in every row: check the join conditions, the filters and the column choice."
        )
    if len(rows) > 1 and _ONE_PER_ITEM.search(question):
        distinct = len({result_fingerprint([row]) for row in rows})
        duplicates = len(rows) - distinct
        if duplicates:
            issues.append(
                f"{duplicates} of {len(rows)} rows are exact duplicates, but the question asks for one row "
                "per item: a join is probably fanning out. Aggregate, or join on the full key."
            )
    fan_out = _fan_out(sql, len(rows), dialect, table_rows)
    if fan_out is not None:
        issues.append(fan_out)
    return issues


def joined_tables(sql: str, dialect: str) -> list[str]:
    """Tables a plain join reads (no aggregation, GROUP BY or DISTINCT), as written in
    ``sql`` (schema and quoting kept, alias dropped); empty otherwise."""
    read = _SQLGLOT_DIALECTS.get(dialect, dialect)
    try:
        tree = sqlglot.parse_one(sql, read=read)
    except Exception:  # noqa: BLE001 - unparseable SQL is not checked
        return []
    if not isinstance(tree, exp.Select) or not tree.args.get("joins"):
        return []
    if tree.args.get("group") or tree.args.get("distinct") or tree.args.get("with"):
        return []
    if any(projection.find(exp.AggFunc) is not None for projection in tree.expressions):
        return []
    if tree.find(exp.Subquery) is not None:
        return []
    tables = set()
    for table in tree.find_all(exp.Table):
        if not table.name:
            continue
        bare = table.copy()
        bare.set("alias", None)
        tables.add(bare.sql(dialect=read))
    return sorted(tables)


def _fan_out(
    sql: str, row_count: int, dialect: str, table_rows: Callable[[str], int | None] | None
) -> str | None:
    if table_rows is None or row_count < 2:
        return None
    tables = joined_tables(sql, dialect)
    if not tables:
        return None
    counts = [table_rows(table) for table in tables]
    if any(count is None for count in counts):
        return None
    largest = max(count for count in counts if count is not None)
    if row_count <= largest:
        return None
    return (
        f"The query returned {row_count} rows, more than the largest table it reads ({largest} rows): "
        "a join is multiplying rows. Join on the full key, or aggregate before joining."
    )
