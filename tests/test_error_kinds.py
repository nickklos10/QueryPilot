"""Every failure has a kind: the SQL (database), the clock (timeout) or the plumbing (upstream).

See src/querypilot/execution/errors.py and docs/research/hardening-2026-12.md (R8).
"""
from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import exc as sa_exc

from querypilot import QueryPilot
from querypilot.core.types import GeneratedSQL
from querypilot.execution.errors import (
    DATABASE,
    TIMEOUT,
    UPSTREAM,
    UpstreamError,
    classify_error,
)


class _Driver(Exception):
    pass


class OperationalError(_Driver):  # the DB-API class name drivers share
    pass


class ProgrammingError(_Driver):
    pass


class ServiceUnavailable(Exception):  # google.api_core
    pass


class BadRequest(Exception):  # google.api_core: BigQuery sends throttling as HTTP 400
    pass


def wrapped(driver_exc: Exception) -> sa_exc.DBAPIError:
    return sa_exc.OperationalError("SELECT 1", {}, driver_exc)


@pytest.mark.parametrize(
    ("exc", "kind", "retryable"),
    [
        # SQLite reports SQL mistakes as OperationalError: still the SQL.
        (sqlite3.OperationalError("no such column: nme"), DATABASE, False),
        (ProgrammingError('column "nme" does not exist'), DATABASE, False),
        (wrapped(OperationalError("server closed the connection unexpectedly")), UPSTREAM, True),
        (wrapped(OperationalError('could not translate host name "db" to address')), UPSTREAM, True),
        (wrapped(OperationalError("FATAL: password authentication failed for user x")), UPSTREAM, False),
        (wrapped(OperationalError("canceling statement due to statement timeout")), TIMEOUT, False),
        (sa_exc.InterfaceError("SELECT 1", {}, _Driver("connection already closed")), UPSTREAM, True),
        (ServiceUnavailable("503 Service Unavailable"), UPSTREAM, True),
        (BadRequest("400 Exceeded rate limits: rateLimitExceeded"), UPSTREAM, True),
        (BadRequest("400 Unrecognized name: nme at [1:8]"), DATABASE, False),
        (ConnectionResetError("connection reset by peer"), UPSTREAM, True),
        (TimeoutError("timed out"), TIMEOUT, False),
        (RuntimeError("syntax error at or near FROM"), DATABASE, False),
    ],
)
def test_classify_error(exc: Exception, kind: str, retryable: bool) -> None:
    found = classify_error(exc)
    assert (found.kind, found.retryable) == (kind, retryable)


class OneShot:
    def __init__(self) -> None:
        self.repairs = 0

    def generate(self, question, schema, max_rows) -> GeneratedSQL:
        return GeneratedSQL(question=question, sql="SELECT customer_name FROM customers")

    def repair(self, question, schema, max_rows, previous_sql, validation) -> GeneratedSQL:
        self.repairs += 1
        return GeneratedSQL(question=question, sql="SELECT customer_name FROM customers")


def test_ask_does_not_repair_an_upstream_failure(demo_db_url: str) -> None:
    generator = OneShot()
    qp = QueryPilot.connect(demo_db_url, generator=generator)

    def down(sql: str, *args, **kwargs):
        raise wrapped(OperationalError("server closed the connection unexpectedly"))

    qp.connector.execute_readonly = down
    with pytest.raises(UpstreamError, match="not a SQL error") as caught:
        qp.ask("customer names")
    assert isinstance(caught.value, ValueError)  # existing `except ValueError` callers still work
    assert generator.repairs == 0
    record = qp.get_audit_records(1)[0]
    assert record.error.startswith("Upstream failure: server closed the connection")

    answer = qp.toolkit(include_ask=True).dispatch("ask_database", {"question": "customer names"})
    assert answer["ok"] is False and answer["kind"] == "upstream" and answer["retryable"] is True
