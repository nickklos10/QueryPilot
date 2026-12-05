"""The cost guard against real BigQuery.

Runs when QUERYPILOT_TEST_BIGQUERY_URL is set (e.g. ``bigquery://my-project``,
with application default credentials) and ``querypilot[bigquery]`` is
installed; otherwise skips. Dry runs are free and ``SELECT 1`` scans nothing,
so the test bills nothing.
"""
from __future__ import annotations

import os

import pytest

pytest.importorskip("sqlalchemy_bigquery")
URL = os.getenv("QUERYPILOT_TEST_BIGQUERY_URL")
pytestmark = pytest.mark.skipif(not URL, reason="QUERYPILOT_TEST_BIGQUERY_URL is not set")

from querypilot.connectors.sqlalchemy import SQLAlchemyConnector
from querypilot.core.config import CostGuardSettings
from querypilot.execution.cost import CostLimitError, check_scan

# A public table of about 35 GB (wikipedia revisions); reading every column is far over the cap.
PUBLIC_TABLE = "`bigquery-public-data.samples.wikipedia`"


@pytest.fixture
def connector() -> SQLAlchemyConnector:
    connector = SQLAlchemyConnector(URL)
    connector.cost_guard = CostGuardSettings(max_bytes_scanned="1 GB")
    return connector


def test_over_cap_query_is_rejected_before_it_runs(connector: SQLAlchemyConnector) -> None:
    estimate = connector.estimate_scan(f"SELECT * FROM {PUBLIC_TABLE}")
    assert estimate is not None and estimate.bytes_scanned is not None
    assert estimate.bytes_scanned > 10 * 10**9
    error = check_scan(estimate, connector.cost_guard)
    assert isinstance(error, CostLimitError)
    assert str(error).startswith("Query would scan ")
    assert "the cap is 1.0 GB" in str(error)


def test_query_under_the_cap_runs_with_the_cap_on_the_job(connector: SQLAlchemyConnector) -> None:
    rows, count = connector.execute_readonly("SELECT 1 AS one")
    assert rows == [{"one": 1}] and count == 1
    processed, _billed = connector.scanned_bytes()
    assert processed == 0


def test_three_part_name_is_validated_and_guarded_end_to_end() -> None:
    from querypilot import QueryPilot

    qp = QueryPilot.connect(URL, schemas=["bigquery-public-data.samples"], cost_guard={"max_bytes_scanned": "1 GB"})
    assert qp.validate_sql(f"SELECT title FROM {PUBLIC_TABLE}").valid
    with pytest.raises(CostLimitError, match="the cap is 1.0 GB"):
        qp.execute_sql(f"SELECT * FROM {PUBLIC_TABLE}")
