"""``truncated`` is exact: QueryPilot fetches one row past the cap and drops it.

Before, a result that reached the cap was reported as possibly cut. A result
of exactly ``max_rows`` rows is complete; only one where more rows matched is
truncated. See docs/research/hardening-2026-12.md (R5).
"""
from __future__ import annotations

from querypilot import QueryPilot


def test_a_result_cut_by_the_cap_is_truncated(demo_db_url: str) -> None:
    qp = QueryPilot.connect(demo_db_url, max_rows=2)  # 3 customers
    result = qp.execute_sql("SELECT customer_name FROM customers ORDER BY customer_name")
    assert result.truncated is True
    assert result.row_count == 2 and len(result.rows) == 2
    assert result.sql.endswith("LIMIT 2")  # the capped SQL, not the probe


def test_a_result_that_exactly_fits_the_cap_is_complete(demo_db_url: str) -> None:
    qp = QueryPilot.connect(demo_db_url, max_rows=3)
    result = qp.execute_sql("SELECT customer_name FROM customers")
    assert result.truncated is False and result.row_count == 3


def test_the_callers_own_limit_is_not_truncation(demo_db_url: str) -> None:
    qp = QueryPilot.connect(demo_db_url, max_rows=2)
    result = qp.execute_sql("SELECT customer_name FROM customers LIMIT 1")
    assert result.truncated is False and result.row_count == 1
    assert qp.validate_sql("SELECT customer_name FROM customers LIMIT 1").fetch_sql is None


def test_the_probe_sql_is_not_in_public_output(demo_db_url: str) -> None:
    qp = QueryPilot.connect(demo_db_url, max_rows=2)
    validation = qp.validate_sql("SELECT customer_name FROM customers")
    assert validation.fetch_sql.endswith("LIMIT 3")
    assert "fetch_sql" not in validation.model_dump()


def test_tool_results_say_whether_rows_were_cut(demo_db_url: str) -> None:
    toolkit = QueryPilot.connect(demo_db_url, max_rows=3).toolkit()
    fits = toolkit.dispatch("run_sql", {"sql": "SELECT customer_name FROM customers"})
    assert fits["truncated"] is False and "note" not in fits

    toolkit = QueryPilot.connect(demo_db_url, max_rows=2).toolkit()
    cut = toolkit.dispatch("run_sql", {"sql": "SELECT customer_name FROM customers"})
    assert cut["truncated"] is True and cut["row_count"] == 2
    assert "more rows matched" in cut["note"]
