"""Warehouse cost guards: scan estimates, rejection before execution, and cost reporting."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import types
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from querypilot import QueryPilot
from querypilot.connectors import cost as scan_cost
from querypilot.connectors.sqlalchemy import SQLAlchemyConnector
from querypilot.core.config import CostGuardSettings, QueryPilotConfig
from querypilot.core.types import DatabaseSchema, GeneratedSQL, ScanEstimate
from querypilot.core.units import format_bytes, parse_bytes
from querypilot.evals.pipeline import CaseResult, run_case
from querypilot.evals.report import render_terminal as render_eval
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite
from querypilot.evals.suite_runner import _build_report
from querypilot.execution.cost import CostLimitError, check_scan, warehouse_cost
from querypilot.project import ProjectConfig, connect_project
from querypilot.quickstart import add_connection_args, connect_from_args
from querypilot.trace import classify
from querypilot.trace.doctor import diagnose, render_markdown
from querypilot.trace.doctor import render_terminal as render_doctor
from querypilot.trace.tools import ToolRegistry
from querypilot.trace.transcript import (
    QUERY,
    ToolCall,
    call_from_record,
    to_audit_record,
)

GB = 10**9

# --------------------------------------------------------------------------- recorded responses

SNOWFLAKE_EXPLAIN = json.dumps(
    {
        "GlobalStats": {"partitionsTotal": 1500, "partitionsAssigned": 1200, "bytesAssigned": 48 * GB},
        "Operations": [
            [
                {"id": 0, "operation": "Result"},
                {
                    "id": 1,
                    "parentOperators": [0],
                    "operation": "TableScan",
                    "objects": ["ANALYTICS.PUBLIC.EVENTS"],
                    "partitionsAssigned": 1200,
                    "partitionsTotal": 1500,
                    "bytesAssigned": 48 * GB,
                },
            ]
        ],
    }
)

DATABRICKS_EXPLAIN_COST = """== Optimized Logical Plan ==
Aggregate [count(1) AS count(1)#5L], Statistics(sizeInBytes=16.0 B, rowCount=1)
+- Project, Statistics(sizeInBytes=12.0 GiB)
   +- Relation spark_catalog.analytics.events[event_date#1,user_id#2] parquet, Statistics(sizeInBytes=48.0 GiB)

== Physical Plan ==
AdaptiveSparkPlan isFinalPlan=false
+- FileScan parquet spark_catalog.analytics.events[event_date#1]
"""

REDSHIFT_EXPLAIN = [
    "XN HashAggregate  (cost=131000000.97..131000003.41 rows=576 width=17)",
    "  ->  XN Hash Join DS_BCAST_INNER  (cost=4.00..130000000.00 rows=8798 width=17)",
    "        ->  XN Seq Scan on events  (cost=0.00..87.98 rows=8798 width=17)",
    "        ->  XN Seq Scan on users  (cost=0.00..2.00 rows=200 width=8)",
]

TRINO_EXPLAIN_IO = json.dumps(
    {
        "inputTableColumnInfos": [
            {
                "table": {"catalog": "hive", "schemaTable": {"schema": "web", "table": "events"}},
                "columnConstraints": [],
                "estimate": {"outputRowCount": 1e9, "outputSizeInBytes": 4.8e10, "cpuCost": 4.8e10},
            }
        ],
        "estimate": {"outputRowCount": 1e9, "outputSizeInBytes": 4.8e10},
    }
)


def test_parsers_read_recorded_estimates() -> None:
    snowflake = scan_cost.snowflake_estimate(SNOWFLAKE_EXPLAIN)
    assert (snowflake.partitions_scanned, snowflake.partitions_total) == (1200, 1500)
    assert snowflake.bytes_scanned == 48 * GB
    assert snowflake.tables == {"ANALYTICS.PUBLIC.EVENTS": 1200}

    databricks = scan_cost.databricks_estimate(DATABRICKS_EXPLAIN_COST)
    assert databricks.bytes_scanned == 48 * 2**30
    assert list(databricks.tables) == ["spark_catalog.analytics.events"]

    redshift = scan_cost.redshift_estimate(REDSHIFT_EXPLAIN)
    assert redshift.explain_cost == pytest.approx(131000003.41)
    assert list(redshift.tables) == ["events", "users"]

    trino = scan_cost.trino_estimate(TRINO_EXPLAIN_IO)
    assert trino.bytes_scanned == 48 * GB
    assert trino.tables == {"hive.web.events": 48 * GB}


def test_tables_without_statistics_make_the_estimate_unknown() -> None:
    plan = "== Optimized Logical Plan ==\n+- Relation default.t[a#1] parquet, Statistics(sizeInBytes=8.0 EiB)\n"
    assert scan_cost.databricks_estimate(plan).bytes_scanned is None
    io = {"inputTableColumnInfos": [{"table": {"catalog": "c"}, "estimate": {"outputSizeInBytes": "NaN"}}]}
    assert scan_cost.trino_estimate(io).bytes_scanned is None
    assert scan_cost.snowflake_clustering_columns("LINEAR(event_date, region)") == ["event_date", "region"]


def test_sizes_parse_and_format() -> None:
    assert parse_bytes("5 GB") == 5 * GB
    assert parse_bytes("2GiB") == 2 * 2**30
    assert parse_bytes(1000) == 1000
    assert format_bytes(48 * GB) == "48.0 GB"
    assert format_bytes(512) == "512 B"
    with pytest.raises(ValueError):
        parse_bytes("five gigs")


def test_settings_parse_sizes_and_reject_unsafe_warehouse_names() -> None:
    settings = CostGuardSettings(max_bytes_scanned="5 GB", warehouse="agent_xs")
    assert settings.max_bytes_scanned == 5 * GB and settings.caps
    assert not CostGuardSettings().caps
    with pytest.raises(ValidationError):
        CostGuardSettings(warehouse="x; DROP TABLE t")
    with pytest.raises(ValidationError):
        CostGuardSettings(max_bytes_scanned="lots")


def test_rejection_says_what_it_scans_the_cap_and_how_to_narrow_it() -> None:
    estimate = ScanEstimate(
        engine="bigquery",
        bytes_scanned=48 * GB,
        tables={"analytics.events": None},
        partition_columns={"analytics.events": ["event_date", "user_id"]},
    )
    error = check_scan(estimate, CostGuardSettings(max_bytes_scanned="5 GB"))
    assert error is not None
    assert str(error) == (
        "Query would scan 48.0 GB; the cap is 5.0 GB. Filter on the partition column event_date "
        "of analytics.events (then user_id) to narrow it."
    )
    assert error.feedback[0] == str(error)
    assert all(line.startswith("Hint: ") for line in error.feedback[1:])
    assert check_scan(estimate, CostGuardSettings(max_bytes_scanned="50 GB")) is None
    assert check_scan(None, CostGuardSettings(max_bytes_scanned=1)) is None

    snowflake = check_scan(
        scan_cost.snowflake_estimate(SNOWFLAKE_EXPLAIN), CostGuardSettings(max_partitions_scanned=100)
    )
    assert snowflake is not None and "read 1,200 of 1,500 micro-partitions; the cap is 100" in str(snowflake)
    redshift = check_scan(scan_cost.redshift_estimate(REDSHIFT_EXPLAIN), CostGuardSettings(max_explain_cost=1e6))
    assert redshift is not None and "the cap is 1,000,000" in str(redshift)
    assert any("DS_BCAST" in hint for hint in redshift.hints)


def test_warehouse_cost_by_bytes_or_by_time() -> None:
    settings = CostGuardSettings(credits_per_hour=1, price_per_credit=3.0)
    assert warehouse_cost(settings, "bigquery", bytes_billed=2**40, execution_time_ms=10) == pytest.approx(6.25)
    assert warehouse_cost(settings, "snowflake", bytes_billed=None, execution_time_ms=3_600_000) == pytest.approx(3.0)
    assert warehouse_cost(CostGuardSettings(), "snowflake", bytes_billed=None, execution_time_ms=1000) is None


# --------------------------------------------------------------------------- BigQuery, end to end
#
# A SQLite database stands in for the warehouse: queries really run, while the
# BigQuery DB-API pieces (dry-run cursor, client, query job) are recorded fakes.


class QueryJobConfig:
    def __init__(self, dry_run: bool = False, use_query_cache: bool = True) -> None:
        self.dry_run = dry_run
        self.use_query_cache = use_query_cache
        self.maximum_bytes_billed: int | None = None


@pytest.fixture(autouse=True)
def fake_bigquery_module(monkeypatch: pytest.MonkeyPatch) -> None:
    bigquery = types.ModuleType("google.cloud.bigquery")
    bigquery.QueryJobConfig = QueryJobConfig
    cloud = types.ModuleType("google.cloud")
    cloud.bigquery = bigquery
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", bigquery)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    if "google" not in sys.modules:
        monkeypatch.setitem(sys.modules, "google", types.ModuleType("google"))


class Ref:
    def __init__(self, dataset_id: str, table_id: str) -> None:
        self.dataset_id, self.table_id = dataset_id, table_id


class Job:
    def __init__(self, processed: int, billed: int | None = None) -> None:
        self.total_bytes_processed = processed
        self.total_bytes_billed = billed if billed is not None else processed
        self.referenced_tables = [Ref("analytics", "events")]


class FakeClient:
    def __init__(self, default_cap: int | None = None) -> None:
        self.default_query_job_config: QueryJobConfig | None = None
        if default_cap is not None:
            self.default_query_job_config = QueryJobConfig()
            self.default_query_job_config.maximum_bytes_billed = default_cap
        self.caps_seen: list[int | None] = []
        self.warehouse: Warehouse | None = None
        self.jobs: dict[str, Job] = {}

    def query(self, sql: str, job_config: QueryJobConfig) -> Job:
        # Dry runs go through jobs.insert (client.query), like the real connector.
        assert job_config.dry_run and not job_config.use_query_cache
        assert self.warehouse is not None
        self.warehouse.dry_runs.append(sql)
        return Job(self.warehouse.scan_bytes(sql))

    def get_job(self, job_id: str, project: str | None = None, location: str | None = None) -> Job:
        return self.jobs[job_id]

    def get_table(self, ref: Ref) -> Any:
        partitioning = types.SimpleNamespace(field="event_date")
        return types.SimpleNamespace(time_partitioning=partitioning, range_partitioning=None, clustering_fields=["user_id"])


class Warehouse:
    """Recorded BigQuery behaviour: what a dry run reports and which statements really ran."""

    def __init__(self, scan_bytes, client: FakeClient | None = None) -> None:
        self.scan_bytes = scan_bytes
        self.client = client or FakeClient()
        self.client.warehouse = self
        self.dry_runs: list[str] = []
        self.executed: list[str] = []


class ResultProxy:
    def __init__(self, result: Any, job: Job, job_id: str) -> None:
        self._result = result
        # The DB-API cursor's RowIterator: processed bytes with the rows, billed via jobs.get.
        rows = types.SimpleNamespace(total_bytes_processed=job.total_bytes_processed, job_id=job_id, project="p", location="US")
        self.cursor = types.SimpleNamespace(_query_rows=rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self._result.close()

    def keys(self):
        return self._result.keys()

    def __iter__(self):
        return iter(self._result)


class ConnectionProxy:
    def __init__(self, conn: Any, warehouse: Warehouse) -> None:
        self._conn = conn
        self.warehouse = warehouse
        self.dialect = conn.dialect
        dbapi = types.SimpleNamespace(_client=warehouse.client)
        self.connection = types.SimpleNamespace(dbapi_connection=dbapi)

    def execute(self, statement, *params):
        sql = str(statement)
        self.warehouse.executed.append(sql)
        config = self.warehouse.client.default_query_job_config
        self.warehouse.client.caps_seen.append(config.maximum_bytes_billed if config else None)
        scanned = self.warehouse.scan_bytes(sql)
        job_id = f"job-{len(self.warehouse.executed)}"
        job = self.warehouse.client.jobs[job_id] = Job(scanned, billed=max(scanned, 10 * 10**6))
        return ResultProxy(self._conn.execute(statement, *params), job, job_id)


def make_db(path: Path) -> str:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE events (event_date TEXT, user_id INTEGER, amount REAL);
        INSERT INTO events VALUES ('2026-11-01', 1, 10.0), ('2026-11-02', 2, 5.0), ('2026-12-01', 1, 7.5);
        """
    )
    connection.commit()
    connection.close()
    return f"sqlite:///{path}"


def bigquery_connector(url: str, warehouse: Warehouse) -> SQLAlchemyConnector:
    connector = SQLAlchemyConnector(url)
    schema = connector.get_schema()
    connector.backend = "bigquery"
    connector.get_schema = lambda: schema  # type: ignore[method-assign]

    @contextmanager
    def session(role: str | None):
        with connector.engine.connect() as conn:
            transaction = conn.begin()
            try:
                yield ConnectionProxy(conn, warehouse)
            finally:
                transaction.rollback()

    connector._session = session  # type: ignore[method-assign]
    return connector


def full_scan_unless_filtered(sql: str) -> int:
    """48 GB for a full scan; 1 GB once the query filters on the partition column."""
    return 1 * GB if "event_date" in sql.split("FROM", 1)[-1] else 48 * GB


class Scripted:
    def __init__(self, *sqls: str) -> None:
        self.sqls = list(sqls)
        self.repairs: list[list[str]] = []

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        return GeneratedSQL(question=question, sql=self.sqls.pop(0))

    def repair(self, question, schema, max_rows, previous_sql, validation) -> GeneratedSQL:
        self.repairs.append(list(validation.errors))
        return GeneratedSQL(question=question, sql=self.sqls.pop(0))


def client(tmp_path: Path, warehouse: Warehouse, generator=None, **guard: Any) -> QueryPilot:
    connector = bigquery_connector(make_db(tmp_path / "wh.db"), warehouse)
    config = QueryPilotConfig(dialect="bigquery", cost_guard=CostGuardSettings(**guard))
    return QueryPilot(connector, config, generator=generator)


def test_over_cap_query_is_rejected_before_it_runs(tmp_path: Path) -> None:
    warehouse = Warehouse(full_scan_unless_filtered)
    qp = client(tmp_path, warehouse, max_bytes_scanned="5 GB")

    with pytest.raises(CostLimitError) as caught:
        qp.execute_sql("SELECT user_id, amount FROM events")

    assert str(caught.value) == (
        "Query would scan 48.0 GB; the cap is 5.0 GB. Filter on the partition column event_date "
        "of analytics.events (then user_id) to narrow it."
    )
    assert len(warehouse.dry_runs) == 1
    assert warehouse.executed == []  # never ran, never billed
    record = qp.get_audit_records(1)[0]
    assert record.executed is False and record.bytes_scanned == 48 * GB
    assert record.error.startswith("Cost guard: Query would scan 48.0 GB")


def test_under_cap_query_runs_with_the_cap_on_the_job_and_reports_its_cost(tmp_path: Path) -> None:
    warehouse = Warehouse(full_scan_unless_filtered)
    qp = client(tmp_path, warehouse, max_bytes_scanned="5 GB")

    result = qp.execute_sql("SELECT user_id, amount FROM events WHERE event_date >= '2026-12-01'")

    assert result.rows == [{"user_id": 1, "amount": 7.5}]
    assert warehouse.client.caps_seen == [5 * GB]  # the cap reaches the job config
    assert result.bytes_scanned == 1 * GB
    assert result.warehouse_cost_usd == pytest.approx(1 * GB / 2**40 * 6.25, rel=1e-4)
    record = qp.get_audit_records(1)[0]
    assert (record.bytes_scanned, record.warehouse_cost_usd) == (result.bytes_scanned, result.warehouse_cost_usd)


def test_a_tighter_cap_already_on_the_connection_stays(tmp_path: Path) -> None:
    warehouse = Warehouse(lambda sql: 1000, client=FakeClient(default_cap=2 * GB))
    qp = client(tmp_path, warehouse, max_bytes_scanned="5 GB")
    qp.execute_sql("SELECT user_id FROM events")
    assert warehouse.client.caps_seen == [2 * GB]


def test_without_caps_nothing_is_estimated_but_billed_bytes_are_still_reported(tmp_path: Path) -> None:
    warehouse = Warehouse(lambda sql: 3 * GB)
    qp = client(tmp_path, warehouse)
    result = qp.execute_sql("SELECT user_id FROM events")
    assert warehouse.dry_runs == [] and warehouse.client.caps_seen == [None]
    assert result.bytes_scanned == 3 * GB and result.warehouse_cost_usd is not None


def test_the_model_repairs_an_over_cap_query_from_the_feedback(tmp_path: Path) -> None:
    generator = Scripted(
        "SELECT SUM(amount) AS total FROM events",
        "SELECT SUM(amount) AS total FROM events WHERE event_date >= '2026-11-01'",
    )
    warehouse = Warehouse(full_scan_unless_filtered)
    qp = client(tmp_path, warehouse, generator, max_bytes_scanned="5 GB")

    answer = qp.ask("Total amount since November?")

    assert answer.rows == [{"total": 22.5}]
    assert generator.repairs[0][0].startswith("Query would scan 48.0 GB; the cap is 5.0 GB.")
    assert "partition column event_date" in generator.repairs[0][0]
    assert len(warehouse.executed) == 1  # only the narrowed query ran
    assert answer.bytes_scanned == 1 * GB
    ask_record = next(r for r in qp.get_audit_records(20) if r.operation == "ask")
    assert ask_record.bytes_scanned == 1 * GB and ask_record.warehouse_cost_usd is not None


def test_toolkit_returns_the_rejection_as_repairable_feedback(tmp_path: Path) -> None:
    qp = client(tmp_path, Warehouse(full_scan_unless_filtered), max_bytes_scanned="5 GB")
    toolkit = qp.toolkit()

    rejected = toolkit.dispatch("run_sql", {"sql": "SELECT * FROM events"})
    assert rejected["ok"] is False
    assert rejected["error"].startswith("Query would scan 48.0 GB; the cap is 5.0 GB.")
    assert rejected["hints"]

    ok = toolkit.dispatch("run_sql", {"sql": "SELECT user_id FROM events WHERE event_date = '2026-11-01'"})
    assert ok["ok"] is True and ok["bytes_scanned"] == 1 * GB and ok["warehouse_cost_usd"] > 0


class DryRunDenied(FakeClient):
    """A client whose dry runs fail (no permission), while queries still run."""

    def query(self, sql: str, job_config: QueryJobConfig) -> Job:
        raise PermissionError("Access Denied: bigquery.jobs.create permission\nsecond line")


def test_a_failed_estimate_denies_the_query_by_default(tmp_path: Path) -> None:
    warehouse = Warehouse(full_scan_unless_filtered, DryRunDenied())
    qp = client(tmp_path, warehouse, max_bytes_scanned="5 GB")

    with pytest.raises(CostLimitError) as caught:
        qp.execute_sql("SELECT user_id FROM events")

    assert str(caught.value) == (
        "The warehouse could not estimate this query's scan, so the cost guard did not run it: "
        "PermissionError: Access Denied: bigquery.jobs.create permission"
    )
    assert any("on_estimate_error: allow" in hint for hint in caught.value.hints)
    assert warehouse.executed == []
    record = qp.get_audit_records(1)[0]
    assert record.executed is False and record.bytes_scanned is None
    # The agent toolkit gets it as feedback, not an exception.
    rejected = qp.toolkit().dispatch("run_sql", {"sql": "SELECT user_id FROM events"})
    assert rejected["ok"] is False and rejected["error"].startswith("The warehouse could not estimate")


def test_on_estimate_error_allow_runs_the_query_unguarded(tmp_path: Path) -> None:
    warehouse = Warehouse(full_scan_unless_filtered, DryRunDenied())
    qp = client(tmp_path, warehouse, max_bytes_scanned="5 GB", on_estimate_error="allow")

    result = qp.execute_sql("SELECT user_id, amount FROM events")

    assert len(result.rows) == 3
    assert warehouse.client.caps_seen == [5 * GB]  # BigQuery still enforces the cap on the job


def test_eval_report_carries_bytes_scanned_and_warehouse_cost(tmp_path: Path) -> None:
    warehouse = Warehouse(full_scan_unless_filtered)
    url = make_db(tmp_path / "wh.db")
    case = BenchmarkCase(
        id="since_november",
        question="Total amount since November?",
        gold_sql="SELECT SUM(amount) AS total FROM events",
        fixture_db=url,
    )

    def factory(_case: BenchmarkCase) -> QueryPilot:
        generator = Scripted(
            "SELECT SUM(amount) AS total FROM events",
            "SELECT SUM(amount) AS total FROM events WHERE event_date >= '2026-11-01'",
        )
        connector = bigquery_connector(url, warehouse)
        config = QueryPilotConfig(dialect="bigquery", cost_guard=CostGuardSettings(max_bytes_scanned="5 GB"))
        return QueryPilot(connector, config, generator=generator)

    result = run_case(case, factory)
    assert result.passed, result.error
    assert result.bytes_scanned == 1 * GB
    assert result.warehouse_cost_usd is not None
    assert result.cost_rejections == 1

    suite = BenchmarkSuite(name="cost", fixture_db=url, cases=[case])
    now = datetime.now(UTC)
    other = CaseResult(id="other", passed=True, bytes_scanned=2 * GB, warehouse_cost_usd=0.01)
    report = _build_report(
        suite=suite,
        results=[result, other],
        started_at=now,
        finished_at=now,
        duration_ms=1,
        generator_name="scripted",
        model_name=None,
        database_url=url,
    )
    assert report.total_bytes_scanned == 3 * GB
    assert report.cost_rejections == 1 and report.warehouse_cost_cases == 2
    text = render_eval(report, color=False)
    assert "warehouse scanned     3.0 GB" in text
    assert "cost guard rejected   1 queries before they ran" in text


# --------------------------------------------------------------------------- Snowflake


class Rows(list):
    def scalar(self):
        return self[0][0] if self else None


class RecordingConnection:
    """Replays recorded rows for each statement prefix and records what was sent."""

    def __init__(self, responses: dict[str, list[tuple]]) -> None:
        self.responses = responses
        self.statements: list[str] = []

    def execute(self, statement, *params):
        sql = str(statement)
        self.statements.append(sql)
        return Rows(next((rows for prefix, rows in self.responses.items() if sql.startswith(prefix)), []))


def test_snowflake_explains_first_and_names_the_clustering_key(tmp_path: Path) -> None:
    connector = SQLAlchemyConnector(make_db(tmp_path / "sf.db"))
    connector.backend = "snowflake"
    connector.cost_guard = CostGuardSettings(max_partitions_scanned=100, warehouse="agent_xs")
    assert connector._session_statements() == [
        "ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = 10",
        "USE WAREHOUSE agent_xs",
    ]
    recording = RecordingConnection(
        {"EXPLAIN USING JSON ": [(SNOWFLAKE_EXPLAIN,)], "SELECT clustering_key": [("LINEAR(EVENT_DATE)",)]}
    )

    @contextmanager
    def session(role: str | None):
        yield recording

    connector._session = session  # type: ignore[method-assign]
    estimate = connector.estimate_scan("SELECT * FROM events")
    assert recording.statements[0] == "EXPLAIN USING JSON SELECT * FROM events"
    assert estimate is not None and estimate.partitions_scanned == 1200
    assert estimate.partition_columns == {"ANALYTICS.PUBLIC.EVENTS": ["EVENT_DATE"]}
    error = check_scan(estimate, connector.cost_guard)
    assert error is not None
    assert "Filter on the clustering key column EVENT_DATE of ANALYTICS.PUBLIC.EVENTS" in str(error)


def test_engines_without_estimates_run_unguarded(tmp_path: Path) -> None:
    qp = QueryPilot.connect(make_db(tmp_path / "plain.db"), cost_guard={"max_bytes_scanned": "1 B"})
    result = qp.execute_sql("SELECT user_id FROM events")
    assert result.row_count == 3 and result.bytes_scanned is None


def test_project_config_and_cli_flag_set_the_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = make_db(tmp_path / "proj.db")
    config = ProjectConfig.model_validate(
        {"database_url": url, "cost_guard": {"max_bytes_scanned": "5 GB", "credits_per_hour": 1}}
    )
    qp = connect_project(config)
    assert qp.config.cost_guard.max_bytes_scanned == 5 * GB
    assert qp.connector.cost_guard is qp.config.cost_guard

    monkeypatch.chdir(tmp_path)  # no querypilot.yaml here
    monkeypatch.delenv("QUERYPILOT_CONFIG", raising=False)
    parser = argparse.ArgumentParser()
    add_connection_args(parser, generator=False)
    qp = connect_from_args(parser.parse_args(["--db", url, "--max-bytes-scanned", "2 GB"]))
    assert qp.config.cost_guard.max_bytes_scanned == 2 * GB


# --------------------------------------------------------------------------- trace doctor


def test_doctor_reports_warehouse_cost_and_cost_guard_rejections() -> None:
    def call(call_id: str, output: str, sql: str) -> ToolCall:
        tool_call = ToolCall(call_id=call_id, tool="mcp__querypilot__run_sql", kind=QUERY, sql=sql, dialect="bigquery")
        tool_call.apply_result(output, is_error=False, ended_at=None)
        return tool_call

    ok = json.dumps({"ok": True, "rows": [[1]], "row_count": 1, "bytes_scanned": 2 * GB, "warehouse_cost_usd": 0.0114})
    rejected = json.dumps({"ok": False, "error": "Query would scan 48.0 GB; the cap is 5.0 GB. Filter on ...", "hints": []})
    calls = [
        call("a", ok, "SELECT user_id FROM events WHERE event_date = '2026-11-01'"),
        call("b", rejected, "SELECT * FROM events"),
    ]
    assert calls[0].bytes_scanned == 2 * GB and calls[0].warehouse_cost_usd == pytest.approx(0.0114)
    assert (calls[1].status, calls[1].error_class) == (classify.ERROR, classify.COST_LIMIT)

    # Imported tool calls keep their scan stats.
    restored = call_from_record(to_audit_record(calls[0]), ToolRegistry())
    assert (restored.bytes_scanned, restored.warehouse_cost_usd) == (2 * GB, pytest.approx(0.0114))

    report = diagnose(calls)
    assert report.warehouse.measured == 1 and report.warehouse.bytes_scanned == 2 * GB
    assert report.warehouse.rejected == 1
    assert "warehouse: 2.0 GB scanned by 1 queries, $0.0114 estimated, 1 rejected by the cost guard" in render_doctor(report)
    markdown = render_markdown(report)
    assert "## Warehouse cost" in markdown
    assert any(f.title.startswith("Queries scan more than the warehouse cost cap") for f in report.findings)
