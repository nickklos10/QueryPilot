"""Deterministic repairs: fix a query without calling the model.

The only repair made here is a misspelled column: when validation's sole error
is one unknown column and exactly one column of the tables the query reads is
a close match, the column is renamed in place. The rewritten query goes back
through validation like any other, so this can never let anything through
that validation would reject.
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from querypilot.core.types import DatabaseSchema
from querypilot.validation.feedback import (
    _SQLGLOT_DIALECTS,
    _query_tables,
    _target_tables,
    clean_error,
)

# Minimum difflib ratio between the unknown name and the replacement. 0.8
# accepts a dropped, doubled or swapped letter (customer_nme -> customer_name,
# 0.96) and rejects a different word that shares a stem (amount -> amount_cents, 0.67).
SIMILARITY_THRESHOLD = 0.8


@dataclass(frozen=True)
class ColumnFix:
    sql: str
    column: str
    replacement: str


def fix_unknown_column(
    errors: list[str],
    schema: DatabaseSchema,
    sql: str,
    *,
    threshold: float = SIMILARITY_THRESHOLD,
) -> ColumnFix | None:
    """The query with its one unknown column renamed, or None when that is not unambiguous.

    Fires only when ``errors`` is a single ``Unknown column`` error and exactly
    one column name in the tables the query reads (from ``schema``, the
    schema the caller may see) scores at least ``threshold`` against it.
    """
    if len(errors) != 1:
        return None
    error = clean_error(errors[0])
    if not error.startswith("Unknown column:"):
        return None
    qualifier, _, column = error.split(":", 1)[1].strip().rpartition(".")
    column = column.strip("\"`[]")
    used_tables, aliases = _query_tables(sql, schema)
    targets = _target_tables(column, qualifier, aliases, used_tables, sql)
    if not targets:
        return None

    candidates: dict[str, str] = {}
    for table_name in targets:
        table = schema.get_table(table_name)
        if table is None:
            continue
        for candidate in table.columns:
            ratio = difflib.SequenceMatcher(None, column.lower(), candidate.name.lower()).ratio()
            if ratio >= threshold:
                candidates.setdefault(candidate.name.lower(), candidate.name)
    if len(candidates) != 1:
        return None
    replacement = next(iter(candidates.values()))
    if replacement.lower() == column.lower():
        return None

    rewritten = _rename_column(sql, schema.dialect, column, replacement, aliases, targets)
    if rewritten is None or rewritten == sql:
        return None
    return ColumnFix(sql=rewritten, column=column, replacement=replacement)


def _rename_column(
    sql: str,
    dialect: str,
    column: str,
    replacement: str,
    aliases: dict[str, str],
    targets: list[str],
) -> str | None:
    read = _SQLGLOT_DIALECTS.get(dialect, dialect)
    try:
        tree = sqlglot.parse_one(sql, read=read)
    except Exception:  # noqa: BLE001 - leave unparseable SQL to the model
        return None
    if tree is None:
        return None
    target_set = set(targets)
    changed = False
    for node in tree.find_all(exp.Column):
        if node.name.lower() != column.lower():
            continue
        # A qualified reference is renamed only when its qualifier is one of the
        # tables the error points at.
        if node.table and aliases.get(node.table.lower()) not in target_set:
            continue
        quoted = bool(node.this.args.get("quoted"))
        node.set("this", exp.to_identifier(replacement, quoted=quoted))
        changed = True
    if not changed:
        return None
    try:
        return tree.sql(dialect=read)
    except Exception:  # noqa: BLE001
        return None
