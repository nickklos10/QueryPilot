"""Per-user database roles (``Identity.db_role``) against a real Postgres.

Runs when QUERYPILOT_TEST_POSTGRES_URL is set to a superuser URL (CI's
integration workflow starts a postgres:16 service for it); otherwise skips.
The tests create and drop their own database and roles.
"""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest

psycopg = pytest.importorskip("psycopg")
SERVER_URL = os.getenv("QUERYPILOT_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not SERVER_URL, reason="QUERYPILOT_TEST_POSTGRES_URL is not set")

from psycopg import sql as pgsql

from querypilot import QueryPilot
from querypilot.access import AccessPolicy
from querypilot.access.identity import Identity
from querypilot.core.client import SQLValidationError

SUFFIX = uuid.uuid4().hex[:8]
ROLE = f"qp_analyst_{SUFFIX}"
SEED = f"""
CREATE TABLE customers (id int PRIMARY KEY, name text, tenant_id int);
CREATE TABLE orders (id int PRIMARY KEY, customer_id int, amount numeric(10, 2), tenant_id int);
INSERT INTO customers VALUES (1, 'Ann', 1), (2, 'Bob', 2), (3, 'Cy', 1);
CREATE SEQUENCE invoice_numbers;
INSERT INTO orders SELECT g, 1 + g % 3, g * 1.5, CASE WHEN 1 + g % 3 = 2 THEN 2 ELSE 1 END
FROM generate_series(1, 300) g;
-- The role sees tenant 1's orders only, and no customers at all.
CREATE ROLE {ROLE} NOLOGIN;
GRANT SELECT ON orders TO {ROLE};
ALTER TABLE orders ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_one ON orders TO {ROLE} USING (tenant_id = 1);
"""


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    assert SERVER_URL is not None
    database = f"qp_live_{SUFFIX}"
    with psycopg.connect(SERVER_URL, autocommit=True) as admin:
        admin.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(database)))
    base, _, query = SERVER_URL.partition("?")
    url = f"{base.rpartition('/')[0]}/{database}" + (f"?{query}" if query else "")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(SEED)
    yield url
    with psycopg.connect(SERVER_URL, autocommit=True) as admin:
        admin.execute(pgsql.SQL("DROP DATABASE {} WITH (FORCE)").format(pgsql.Identifier(database)))
        admin.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(ROLE)))


@pytest.fixture
def qp(database_url: str) -> QueryPilot:
    return QueryPilot.connect(database_url, max_rows=1000)


def test_queries_run_as_the_callers_role_under_row_level_security(qp: QueryPilot) -> None:
    analyst = qp.as_user(Identity(name="alice", db_role=ROLE))
    assert analyst.execute_sql("SELECT COUNT(*) AS n FROM orders").rows == [{"n": 200}]
    assert analyst.execute_sql("SELECT current_user AS who").rows == [{"who": ROLE}]
    # The shared connection is unaffected.
    assert qp.execute_sql("SELECT COUNT(*) AS n FROM orders").rows == [{"n": 300}]


def test_the_role_ends_with_the_transaction(qp: QueryPilot) -> None:
    analyst = qp.as_user(Identity(name="alice", db_role=ROLE))
    for _ in range(3):
        analyst.execute_sql("SELECT COUNT(*) AS n FROM orders")
    # Same pool, next checkout: SET LOCAL ROLE did not stick to the connection.
    who = {qp.execute_sql("SELECT current_user AS who").rows[0]["who"] for _ in range(3)}
    assert ROLE not in who


def test_the_database_refuses_what_the_role_cannot_read(qp: QueryPilot) -> None:
    analyst = qp.as_user(Identity(name="alice", db_role=ROLE))
    with pytest.raises(Exception, match="permission denied"):
        analyst.execute_sql("SELECT name FROM customers")


def test_querypilot_policy_and_database_role_both_apply(database_url: str) -> None:
    qp = QueryPilot.connect(
        database_url,
        max_rows=1000,
        access_policy=AccessPolicy(row_filters={"orders": "amount < 100"}),
    )
    analyst = qp.as_user(Identity(name="alice", db_role=ROLE))
    # Tenant 1 (the role's RLS) and amount < 100 (QueryPilot's row filter): ids 1..66, minus tenant 2's.
    expected = sum(1 for g in range(1, 67) if (1 + g % 3) != 2)
    assert analyst.execute_sql("SELECT COUNT(*) AS n FROM orders").rows == [{"n": expected}]


def test_writes_are_refused_by_the_database_as_well(qp: QueryPilot) -> None:
    with pytest.raises(SQLValidationError):
        qp.execute_sql("DELETE FROM orders")
    # Past the validator, the read-only transaction still holds: a SELECT that writes fails.
    with pytest.raises(Exception, match="read-only transaction"):
        qp.connector.execute_readonly("SELECT nextval('invoice_numbers') AS n")
