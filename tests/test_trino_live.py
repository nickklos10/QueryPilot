"""Three-part names and the cost guard against a real Trino.

Runs when QUERYPILOT_TEST_TRINO_URL is set (e.g. ``trino://test@localhost:8080/tpch/tiny``;
CI's integration workflow starts a trinodb/trino service for it) and
``querypilot[trino]`` is installed; otherwise skips. Uses the built-in ``tpch``
catalog, whose tables carry statistics, so EXPLAIN (TYPE IO) has sizes to report.
"""
from __future__ import annotations

import os
import time

import pytest

pytest.importorskip("trino.sqlalchemy")
URL = os.getenv("QUERYPILOT_TEST_TRINO_URL")
pytestmark = pytest.mark.skipif(not URL, reason="QUERYPILOT_TEST_TRINO_URL is not set")

from sqlalchemy import text

from querypilot import QueryPilot
from querypilot.connectors.sqlalchemy import SQLAlchemyConnector
from querypilot.execution.cost import CostLimitError


@pytest.fixture(scope="module")
def connector() -> SQLAlchemyConnector:
    assert URL is not None
    built = SQLAlchemyConnector(URL, timeout_seconds=60)
    # A fresh server answers before its catalogs are loaded; wait for tpch.
    deadline = time.monotonic() + 120
    while True:
        try:
            with built.engine.connect() as conn:
                conn.execute(text("SELECT count(*) FROM tpch.tiny.region")).scalar()
            return built
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(2)


def test_explain_io_gives_a_byte_estimate_per_table(connector: SQLAlchemyConnector) -> None:
    full = connector.estimate_scan("SELECT * FROM lineitem")
    narrow = connector.estimate_scan("SELECT name FROM nation")
    assert full is not None and narrow is not None
    assert list(full.tables) == ["tpch.tiny.lineitem"]
    assert full.bytes_scanned is not None and narrow.bytes_scanned is not None
    assert full.bytes_scanned > 100 * narrow.bytes_scanned > 0


def test_introspection_knows_the_connections_catalog(connector: SQLAlchemyConnector) -> None:
    schema = connector.get_schema()
    assert schema.default_catalog == "tpch"
    # The URL names tpch/tiny, so its tables are the connection's defaults: no catalog or schema.
    nation = schema.get_table("tpch.tiny.nation")
    assert nation is not None and nation.catalog is None and nation.schema_name is None
    assert schema.get_table("nation") is nation
    assert schema.get_table("other.tiny.nation") is None


def test_three_part_names_validate_and_run() -> None:
    assert URL is not None
    qp = QueryPilot.connect(URL, timeout_seconds=60)
    assert qp.execute_sql("SELECT COUNT(*) AS n FROM tpch.tiny.nation").rows == [{"n": 25}]
    assert qp.execute_sql("SELECT COUNT(*) AS n FROM tiny.nation").rows == [{"n": 25}]
    assert not qp.validate_sql("SELECT COUNT(*) AS n FROM other.tiny.nation").valid


def test_the_cost_guard_rejects_a_full_scan_and_runs_a_narrow_one() -> None:
    assert URL is not None
    qp = QueryPilot.connect(URL, timeout_seconds=60, cost_guard={"max_bytes_scanned": "1 MB"})
    with pytest.raises(CostLimitError, match="the cap is 1.0 MB"):
        qp.execute_sql("SELECT * FROM lineitem")
    result = qp.execute_sql("SELECT name FROM nation ORDER BY nationkey")
    assert len(result.rows) == 25
    assert result.scan is not None and result.scan.bytes_scanned is not None
