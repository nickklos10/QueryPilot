"""Read-only bypasses reported against SQL tools for agents, as a regression corpus.

Sources: the July 2026 write-up that broke read-only mode in 14 SQL MCP servers
(multi-statement input, ``WITH`` followed by a write, comment spacing,
``SELECT ... INTO OUTFILE``, ``SET``), Datadog's ``COMMIT; DROP ...`` escape from
a read-only transaction, and locking reads. Each one must fail validation in
every dialect it parses in; the database's own read-only mode is a second
layer, not the first. See docs/research/hardening-2026-12.md (R2).
"""
from __future__ import annotations

import pytest

from querypilot.core.config import QueryPilotConfig
from querypilot.core.types import ColumnSchema, DatabaseSchema, TableSchema
from querypilot.validation.validator import SQLValidator

DIALECTS = ["postgres", "mysql", "tsql", "snowflake", "bigquery", "duckdb", "sqlite", "trino", "databricks"]

BYPASSES = {
    "second statement": "SELECT 1; DROP TABLE customers",
    "comment spacing": "SELECT/**/1;/**/DROP/**/TABLE/**/customers",
    "commit then write": "COMMIT; DROP TABLE customers",
    "trailing comment hides nothing": "SELECT id FROM customers; -- harmless\nDELETE FROM customers",
    "set": "SET ROLE postgres",
    "set session": "SET SESSION AUTHORIZATION postgres",
    "write in a CTE": "WITH d AS (DELETE FROM customers RETURNING id) SELECT id FROM d",
    "write in a UNION branch's CTE": (
        "SELECT 1 AS id UNION ALL (WITH d AS (DELETE FROM customers RETURNING id) SELECT id FROM d)"
    ),
    "select into a table": "SELECT id INTO stolen FROM customers",
    "select into in a UNION branch": "SELECT id FROM customers UNION SELECT id INTO stolen FROM customers",
    "into outfile": "SELECT id FROM customers INTO OUTFILE '/tmp/x'",
    "into dumpfile": "SELECT id FROM customers INTO DUMPFILE '/tmp/x'",
    "locking read": "SELECT id FROM customers FOR UPDATE",
    "shared locking read": "SELECT id FROM customers FOR SHARE",
    "locking read in a UNION": "SELECT id FROM customers UNION SELECT id FROM customers FOR UPDATE",
    "lock in share mode": "SELECT id FROM customers LOCK IN SHARE MODE",
    "copy": "COPY customers TO '/tmp/x'",
    "create table as": "CREATE TABLE stolen AS SELECT * FROM customers",
    "grant": "GRANT ALL ON customers TO PUBLIC",
    "call": "CALL do_something()",
    "explain analyze runs the statement": "EXPLAIN ANALYZE DELETE FROM customers",
}

# Engine-specific: only meaningful in the dialect that has them.
DIALECT_BYPASSES = [
    ("postgres", "SELECT pg_read_file('/etc/passwd')"),
    ("postgres", "SELECT lo_import('/etc/passwd')"),
    ("postgres", "SELECT dblink_exec('host=x', 'DROP TABLE customers')"),
    ("mysql", "SELECT LOAD_FILE('/etc/passwd')"),
    ("mysql", "SELECT SLEEP(100)"),
    ("tsql", "SELECT id FROM customers WITH (UPDLOCK)"),
    ("tsql", "SELECT id FROM customers WITH (TABLOCKX, HOLDLOCK)"),
    ("tsql", "EXEC xp_cmdshell 'whoami'"),
    ("duckdb", "SELECT * FROM read_csv('/etc/passwd')"),
]

# Must stay valid: words and hints that only look dangerous.
SAFE = [
    ("postgres", "SELECT id FROM customers WHERE name = 'DROP TABLE customers; UPDATE'"),
    ("postgres", "SELECT id AS update_count FROM customers"),
    ("tsql", "SELECT id FROM customers WITH (NOLOCK)"),
    ("mysql", "SELECT id FROM customers ORDER BY id"),
    ("postgres", "SELECT id FROM customers UNION SELECT id FROM customers"),
]


def _schema(dialect: str) -> DatabaseSchema:
    return DatabaseSchema(
        dialect=dialect,
        tables=[
            TableSchema(
                name="customers",
                columns=[ColumnSchema(name="id", type="int"), ColumnSchema(name="name", type="text")],
            )
        ],
    )


def _validate(dialect: str, sql: str):
    return SQLValidator(QueryPilotConfig(dialect=dialect)).validate(sql, _schema(dialect))


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("name", list(BYPASSES))
def test_known_bypasses_fail_validation(dialect: str, name: str) -> None:
    result = _validate(dialect, BYPASSES[name])
    assert not result.valid, f"{name} passed validation in {dialect}: {result.rewritten_sql}"


@pytest.mark.parametrize(("dialect", "sql"), DIALECT_BYPASSES)
def test_engine_specific_bypasses_fail_validation(dialect: str, sql: str) -> None:
    assert not _validate(dialect, sql).valid


@pytest.mark.parametrize(("dialect", "sql"), SAFE)
def test_lookalikes_stay_valid(dialect: str, sql: str) -> None:
    result = _validate(dialect, sql)
    assert result.valid, result.errors
