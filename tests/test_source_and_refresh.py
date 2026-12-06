"""Every result says where it came from, and a stale schema is re-read before a rejection.

``source`` names the engine, the database, the tables read and the schema the
query was checked against, with no host, user, password or URL options. A
query naming a table or column the cached schema lacks re-reads the schema when
the cache is older than ``schema_refresh_after_seconds`` and is validated
again. See docs/research/hardening-2026-12.md (ask 2, R13).
"""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from querypilot import QueryPilot
from querypilot.connectors.base import connection_label
from querypilot.core.client import SQLValidationError


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "shop.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE orders (id INTEGER, amount REAL)")
        conn.execute("INSERT INTO orders VALUES (1, 10.0), (2, 20.0)")
    return path


def _connect(db: Path, **kwargs) -> QueryPilot:
    return QueryPilot.connect(f"sqlite:///{db}", **kwargs)


def _age(qp: QueryPilot, seconds: float) -> None:
    """Pretend the cached schema was read ``seconds`` ago."""
    qp.get_schema()
    qp._schema_cache.loaded_at -= timedelta(seconds=seconds)


def _count_introspections(qp: QueryPilot, monkeypatch) -> list[int]:
    calls = [0]
    original = qp._schema_connector.get_schema

    def counting():
        calls[0] += 1
        return original()

    monkeypatch.setattr(qp._schema_connector, "get_schema", counting)
    return calls


# --------------------------------------------------------------------------- source


def test_results_name_their_source(db: Path) -> None:
    qp = _connect(db)
    result = qp.execute_sql("SELECT id, amount FROM orders")
    source = result.source
    assert (source.engine, source.database, source.dialect) == ("sqlite", "shop.db", "sqlite")
    assert source.tables == ["orders"]
    assert source.schema_loaded_at is not None and source.schema_refreshed is False

    answer_source = qp.toolkit().dispatch("run_sql", {"sql": "SELECT id FROM orders"})["source"]
    assert answer_source["tables"] == ["orders"] and answer_source["database"] == "shop.db"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgresql://analyst:s3cret@db.internal:5432/prod?sslmode=require&password=x", ("postgresql", "prod")),
        ("databricks://token:dapi123@adb-1.azuredatabricks.net?http_path=/sql/1.0/w/abc&catalog=main", ("databricks", "main")),
        ("snowflake://u:p@acct/analytics/public?token=abc", ("snowflake", "analytics/public")),
        ("sqlite:////var/data/app.db", ("sqlite", "app.db")),
        ("::not a url::", (None, None)),
        (None, (None, None)),
    ],
)
def test_connection_label_leaves_out_secrets_and_hosts(url, expected) -> None:
    label = connection_label(url)
    assert label == expected
    text = repr(label)
    for secret in ("s3cret", "dapi123", "token=abc", "db.internal", "adb-1", "acct", "/var/data"):
        assert secret not in text


# --------------------------------------------------------------------------- refresh before reject


def test_a_new_column_is_found_by_re_reading_a_stale_schema(db: Path, monkeypatch) -> None:
    qp = _connect(db)
    _age(qp, 120)
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE orders ADD COLUMN status TEXT DEFAULT 'paid'")
    calls = _count_introspections(qp, monkeypatch)

    result = qp.execute_sql("SELECT id, status FROM orders")
    assert result.row_count == 2 and result.source.schema_refreshed is True
    assert calls[0] == 1
    # The re-read schema is cached: the next query uses it without another read.
    assert qp.execute_sql("SELECT status FROM orders").source.schema_refreshed is False
    assert calls[0] == 1


def test_a_new_table_is_found_through_the_agent_tool(db: Path) -> None:
    qp = _connect(db)
    _age(qp, 120)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE refunds (order_id INTEGER, amount REAL)")
    payload = qp.toolkit().dispatch("run_sql", {"sql": "SELECT order_id FROM refunds"})
    assert payload["ok"] is True and payload["source"]["schema_refreshed"] is True


def test_validate_sql_reports_the_refresh(db: Path) -> None:
    qp = _connect(db)
    _age(qp, 120)
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE orders ADD COLUMN region TEXT")
    validation = qp.validate_sql("SELECT region FROM orders")
    assert validation.valid and validation.schema_refreshed


def test_a_fresh_schema_is_not_re_read(db: Path, monkeypatch) -> None:
    qp = _connect(db)
    qp.get_schema()  # just read
    calls = _count_introspections(qp, monkeypatch)
    with pytest.raises(SQLValidationError, match="Unknown column"):
        qp.execute_sql("SELECT nope FROM orders")
    assert calls[0] == 0


def test_a_misspelling_costs_one_re_read_per_window(db: Path, monkeypatch) -> None:
    qp = _connect(db)
    _age(qp, 120)
    calls = _count_introspections(qp, monkeypatch)
    for _ in range(3):
        with pytest.raises(SQLValidationError, match="Unknown column"):
            qp.execute_sql("SELECT amonut FROM orders")
    assert calls[0] == 1


def test_refresh_can_be_turned_off(db: Path, monkeypatch) -> None:
    qp = _connect(db, schema_refresh_after_seconds=0)
    _age(qp, 3600)
    calls = _count_introspections(qp, monkeypatch)
    with pytest.raises(SQLValidationError):
        qp.execute_sql("SELECT nope FROM orders")
    assert calls[0] == 0


def test_policy_rejections_never_re_read(db: Path, monkeypatch) -> None:
    qp = _connect(db, blocked_tables=["orders"])
    _age(qp, 120)
    calls = _count_introspections(qp, monkeypatch)
    with pytest.raises(SQLValidationError):
        qp.execute_sql("SELECT id FROM orders")
    with pytest.raises(SQLValidationError):
        qp.execute_sql("DELETE FROM orders")
    assert calls[0] == 0


def test_a_failed_re_read_keeps_the_first_decision(db: Path, monkeypatch) -> None:
    qp = _connect(db)
    _age(qp, 120)

    def broken():
        raise ConnectionError("database went away")

    monkeypatch.setattr(qp._schema_connector, "get_schema", broken)
    with pytest.raises(SQLValidationError, match="Unknown column"):
        qp.execute_sql("SELECT nope FROM orders")
    # The cached schema is kept, so valid queries still run.
    assert qp.execute_sql("SELECT id FROM orders").row_count == 2
