"""The BigQuery code against the real drivers, with only the HTTP faked.

google-cloud-bigquery and sqlalchemy-bigquery run for real: their DB-API
cursor, job and table objects, and the REST requests they send. The fake
answers those requests the way the BigQuery API does, so a driver release that
changes what QueryPilot relies on (the DB-API connection's ``_client``, the
cursor's ``_query_rows``, the request bodies) fails here instead of in
production. Skips unless ``querypilot[bigquery]`` is installed.
"""
from __future__ import annotations

import json
import re
from typing import Any

import pytest

pytest.importorskip("sqlalchemy_bigquery")
requests = pytest.importorskip("requests")

import sqlalchemy_bigquery._helpers as bigquery_helpers
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery

from querypilot import QueryPilot
from querypilot.connectors.sqlalchemy import SQLAlchemyConnector
from querypilot.core.config import CostGuardSettings
from querypilot.execution.cost import CostLimitError

GB = 10**9
PROJECT = "my-proj"
TABLES: dict[tuple[str, str, str], dict[str, Any]] = {
    (PROJECT, "analytics", "events"): {
        "fields": [("event_date", "DATE"), ("tenant", "INT64"), ("amount", "FLOAT64")],
        "timePartitioning": {"type": "DAY", "field": "event_date"},
        "clustering": {"fields": ["tenant"]},
    },
    ("bigquery-public-data", "samples", "wikipedia"): {
        "fields": [("title", "STRING"), ("views", "INT64")],
    },
}


class FakeBigQueryAPI:
    """Answers the BigQuery REST calls the drivers make; records each request."""

    is_mtls = False

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []

    def request(self, method: str, url: str, data: Any = None, headers: Any = None, timeout: Any = None, **_: Any):
        body = json.loads(data) if data else None
        path = url.split("/bigquery/v2", 1)[-1].split("?", 1)[0]
        self.requests.append((method, path, body))
        status, payload = self._route(method, path, body)
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(payload).encode()
        response.headers["content-type"] = "application/json"
        response.encoding = "utf-8"
        response.url = url
        return response

    def calls(self, method: str, suffix: str) -> list[dict | None]:
        """Requests to matching paths, leaving out the pool's ``SELECT 1`` pings."""
        return [
            body
            for m, path, body in self.requests
            if m == method and re.search(suffix, path) and (body or {}).get("query") != "SELECT 1"
        ]

    def _route(self, method: str, path: str, body: dict | None) -> tuple[int, dict]:
        if method == "GET" and (m := re.fullmatch(r"/projects/([^/]+)/datasets", path)):
            datasets = sorted({d for p, d, _ in TABLES if p == m.group(1)})
            return 200, {"datasets": [{"datasetReference": {"projectId": m.group(1), "datasetId": d}} for d in datasets]}
        if method == "GET" and (m := re.fullmatch(r"/projects/([^/]+)/datasets/([^/]+)/tables", path)):
            project, dataset = m.groups()
            return 200, {
                "tables": [
                    {"tableReference": {"projectId": p, "datasetId": d, "tableId": t}, "type": "TABLE"}
                    for p, d, t in TABLES
                    if (p, d) == (project, dataset)
                ]
            }
        if method == "GET" and (m := re.fullmatch(r"/projects/([^/]+)/datasets/([^/]+)/tables/([^/]+)", path)):
            key = m.groups()
            if key not in TABLES:
                return 404, {"error": {"code": 404, "message": f"Not found: Table {'.'.join(key)}"}}
            spec = TABLES[key]
            resource = {
                "tableReference": dict(zip(("projectId", "datasetId", "tableId"), key, strict=True)),
                "type": "TABLE",
                "schema": {"fields": [{"name": n, "type": t, "mode": "NULLABLE"} for n, t in spec["fields"]]},
            }
            resource.update({k: v for k, v in spec.items() if k != "fields"})
            return 200, resource
        if method == "POST" and path == f"/projects/{PROJECT}/jobs":
            # jobs.insert: only dry runs go this way.
            query = body["configuration"]["query"]["query"]
            assert body["configuration"].get("dryRun") is True, body
            referenced = [
                {"projectId": p, "datasetId": d, "tableId": t} for p, d, t in TABLES if f"{d}.{t}" in query
            ]
            processed = str(1 * GB if "event_date >=" in query else 48 * GB)
            return 200, {
                "jobReference": {"projectId": PROJECT, "location": "US"},
                "configuration": body["configuration"],
                "status": {"state": "DONE"},
                "statistics": {
                    "totalBytesProcessed": processed,
                    "query": {"totalBytesProcessed": processed, "referencedTables": referenced},
                },
            }
        if method == "POST" and path == f"/projects/{PROJECT}/queries":
            assert not body.get("dryRun"), "dry runs must go through jobs.insert"
            return 200, {
                "jobReference": {"projectId": PROJECT, "jobId": "job-1", "location": "US"},
                "jobComplete": True,
                "totalBytesProcessed": str(1 * GB),
                "totalRows": "1",
                "schema": {"fields": [{"name": "n", "type": "INTEGER"}]},
                "rows": [{"f": [{"v": "3"}]}],
            }
        if method == "GET" and path == f"/projects/{PROJECT}/jobs/job-1":
            return 200, {
                "jobReference": {"projectId": PROJECT, "jobId": "job-1", "location": "US"},
                "configuration": {"query": {"query": "SELECT 1"}},
                "status": {"state": "DONE"},
                "statistics": {"query": {"totalBytesProcessed": str(1 * GB), "totalBytesBilled": str(1 * GB + 2**20)}},
            }
        return 404, {"error": {"code": 404, "message": f"Unexpected {method} {path}"}}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> FakeBigQueryAPI:
    api = FakeBigQueryAPI()
    client = bigquery.Client(project=PROJECT, credentials=AnonymousCredentials(), _http=api)
    # sqlalchemy-bigquery builds its client here from the URL; hand it the real
    # client on the fake transport, so the dialect and DB-API layers run unchanged.
    monkeypatch.setattr(bigquery_helpers, "create_bigquery_client", lambda *args, **kwargs: client)
    return api


def connector(**guard: Any) -> SQLAlchemyConnector:
    built = SQLAlchemyConnector(f"bigquery://{PROJECT}")
    built.cost_guard = CostGuardSettings(**guard) if guard else None
    return built


@pytest.mark.filterwarnings("ignore:Cannot create BigQuery Storage client")
class TestBigQueryDrivers:
    def test_the_dbapi_connection_exposes_the_client(self, api: FakeBigQueryAPI) -> None:
        with connector().engine.connect() as conn:
            assert isinstance(conn.connection.dbapi_connection._client, bigquery.Client)

    def test_dry_run_is_a_dry_run_job_and_reads_its_statistics(self, api: FakeBigQueryAPI) -> None:
        estimate = connector(max_bytes_scanned="10 GB").estimate_scan("SELECT * FROM analytics.events")
        (job,) = api.calls("POST", r"/jobs$")
        assert job["configuration"]["dryRun"] is True
        assert job["configuration"]["query"]["useQueryCache"] is False
        assert estimate.bytes_scanned == 48 * GB
        assert list(estimate.tables) == ["analytics.events"]
        # Over the cap: the partitioning and clustering columns, from tables.get.
        assert estimate.partition_columns == {"analytics.events": ["event_date", "tenant"]}
        assert not api.calls("POST", r"/queries$"), "a dry run never runs the query"

    def test_parameters_are_inlined_for_the_dry_run(self, api: FakeBigQueryAPI) -> None:
        estimate = connector().estimate_scan(
            "SELECT * FROM analytics.events WHERE event_date >= :since", {"since": "2026-11-01"}
        )
        (job,) = api.calls("POST", r"/jobs$")
        assert "'2026-11-01'" in job["configuration"]["query"]["query"]
        assert estimate.bytes_scanned == 1 * GB

    def test_run_carries_the_byte_cap_and_reports_processed_and_billed(self, api: FakeBigQueryAPI) -> None:
        built = connector(max_bytes_scanned="5 GB")
        rows, count = built.execute_readonly("SELECT COUNT(*) AS n FROM analytics.events")
        assert rows == [{"n": 3}] and count == 1
        (query,) = api.calls("POST", r"/queries$")
        assert query["maximumBytesBilled"] == str(5 * GB)
        assert built.scanned_bytes() == (1 * GB, 1 * GB + 2**20)

    def test_introspection_splits_dataset_dot_table(self, api: FakeBigQueryAPI) -> None:
        schema = connector().get_schema()
        events = schema.get_table("analytics.events")
        assert events is not None and (events.catalog, events.schema_name, events.name) == (None, "analytics", "events")
        assert [c.name for c in events.columns] == ["event_date", "tenant", "amount"]
        assert schema.default_catalog == PROJECT

    def test_a_dataset_in_another_project_is_introspected_with_its_project(self, api: FakeBigQueryAPI) -> None:
        schema = SQLAlchemyConnector(f"bigquery://{PROJECT}", schemas=["bigquery-public-data.samples"]).get_schema()
        wikipedia = schema.get_table("bigquery-public-data.samples.wikipedia")
        assert wikipedia is not None and wikipedia.catalog == "bigquery-public-data"
        assert [c.name for c in wikipedia.columns] == ["title", "views"]

    def test_end_to_end_the_guard_rejects_then_allows(self, api: FakeBigQueryAPI) -> None:
        qp = QueryPilot.connect(f"bigquery://{PROJECT}", cost_guard={"max_bytes_scanned": "10 GB"})
        with pytest.raises(CostLimitError, match="the cap is 10.0 GB"):
            qp.execute_sql("SELECT amount FROM `my-proj.analytics.events`")
        assert not api.calls("POST", r"/queries$")
        result = qp.execute_sql("SELECT COUNT(*) AS n FROM analytics.events WHERE event_date >= '2026-11-01'")
        assert result.rows == [{"n": 3}]
        assert result.bytes_scanned == 1 * GB
