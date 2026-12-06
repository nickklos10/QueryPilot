from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from querypilot.access import AccessPolicy
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite
from querypilot.server.app import create_app


def test_server_schema_validate_execute_and_ask_endpoints(demo_db_url: str) -> None:
    app = create_app(database_url=demo_db_url, dialect="sqlite", max_rows=2)
    client = TestClient(app)

    schema_response = client.get("/schema")
    validate_response = client.post("/validate-sql", json={"sql": "SELECT * FROM customers"})
    execute_response = client.post(
        "/execute-sql",
        json={"sql": "SELECT customer_name, revenue FROM customers ORDER BY revenue DESC"},
    )
    ask_response = client.post(
        "/ask",
        json={"question": "Which customers generated the most revenue?"},
    )

    assert schema_response.status_code == 200
    assert schema_response.json()["tables"][0]["name"] == "customers"
    assert validate_response.status_code == 200
    assert validate_response.json()["rewritten_sql"] == "SELECT * FROM customers LIMIT 2"
    assert execute_response.status_code == 200
    assert execute_response.json()["row_count"] == 2
    assert ask_response.status_code == 200
    assert ask_response.json()["validation"]["valid"] is True


def test_server_returns_400_for_unsafe_execution(demo_db_url: str) -> None:
    app = create_app(database_url=demo_db_url, dialect="sqlite")
    client = TestClient(app)

    response = client.post("/execute-sql", json={"sql": "DROP TABLE customers"})

    assert response.status_code == 400
    assert "SQL validation failed" in response.json()["detail"]


def test_server_eval_endpoint_uses_admin_configured_fixture(demo_db_url: str, tmp_path: Path) -> None:
    fixture = tmp_path / "eval.db"
    with sqlite3.connect(fixture) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO customers VALUES (1)")
    suite = BenchmarkSuite(
        name="smoke",
        fixture_db=f"sqlite:///{fixture}",
        cases=[BenchmarkCase(
            id="count_customers",
            question="Count of customers",
            gold_sql="SELECT COUNT(*) AS count FROM customers",
        )],
    )
    app = create_app(database_url=demo_db_url, admin_token="test-admin", eval_suite=suite)
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-admin"}

    assert client.post("/evals/run").status_code == 401
    assert client.post("/evals/run", headers=headers, json={"cases": []}).status_code == 422
    response = client.post("/evals/run", headers=headers)

    assert response.status_code == 200
    assert response.json()["total"] == response.json()["passed"] == 1
    assert response.json()["case_results"][0]["rowset_match"]["normalized_gold_rows"] == [{"count": 1}]


def test_server_eval_requires_admin_and_local_fixture(demo_db_url: str) -> None:
    suite = BenchmarkSuite(name="smoke", fixture_db="sqlite:///:memory:", cases=[
        BenchmarkCase(id="count", question="Count of customers"),
    ])
    with pytest.raises(ValueError, match="administrator token"):
        create_app(database_url=demo_db_url, eval_suite=suite)
    with pytest.raises(ValueError, match="SQLite fixture files"):
        create_app(database_url=demo_db_url, admin_token="test-admin", eval_suite=suite)
    same_db_suite = suite.model_copy(update={"fixture_db": demo_db_url})
    with pytest.raises(ValueError, match="separate from the serving database"):
        create_app(database_url=demo_db_url, admin_token="test-admin", eval_suite=same_db_suite)


def test_server_requires_configured_tokens_and_hides_disabled_admin_routes(demo_db_url: str) -> None:
    client = TestClient(create_app(database_url=demo_db_url, api_token="test-reader"))

    assert client.get("/health").status_code == 200
    assert client.get("/schema").status_code == 401
    assert client.get("/schema", headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert client.get("/schema", headers={"Authorization": "Bearer test-reader"}).status_code == 200
    assert client.get("/audit/recent").status_code == 404
    assert client.post("/evals/run").status_code == 404


def test_create_app_accepts_existing_querypilot(demo_db_url: str) -> None:
    from querypilot import QueryPilot

    qp = QueryPilot.connect(demo_db_url, dialect="sqlite")
    app = create_app(querypilot=qp)
    client = TestClient(app)

    response = client.post("/search-schema", json={"query": "customers"})

    assert response.status_code == 200
    assert response.json()[0]["table"] == "customers"


def test_server_propagates_audit_metadata_and_lists_recent_records(demo_db_url: str) -> None:
    app = create_app(database_url=demo_db_url, dialect="sqlite", api_token="test-reader", admin_token="test-admin")
    client = TestClient(app)

    response = client.post(
        "/execute-sql",
        headers={"Authorization": "Bearer test-reader"},
        json={
            "sql": "SELECT customer_name FROM customers LIMIT 1",
            "metadata": {
                "actor": "agent-1",
                "session_id": "session-1",
                "app_name": "dashboard",
                "trace_id": "trace-1",
            },
        },
    )
    assert client.get("/audit/recent", headers={"Authorization": "Bearer test-reader"}).status_code == 401
    headers = {"Authorization": "Bearer test-admin"}
    assert client.get("/audit/recent?limit=1001", headers=headers).status_code == 422
    recent = client.get("/audit/recent", headers=headers)

    assert response.status_code == 200
    assert response.json()["audit_id"] is not None
    assert recent.status_code == 200
    assert recent.json()[0]["audit_id"] == response.json()["audit_id"]
    assert recent.json()[0]["actor"] == "agent-1"
    assert recent.json()[0]["trace_id"] == "trace-1"


def test_server_enforces_access_policy(demo_db_url: str) -> None:
    app = create_app(
        database_url=demo_db_url,
        dialect="sqlite",
        access_policy=AccessPolicy(blocked_columns={"customers": ["revenue"]}),
    )
    client = TestClient(app)

    response = client.post("/validate-sql", json={"sql": "SELECT revenue FROM customers"})

    assert response.status_code == 200
    assert response.json()["valid"] is False
    assert "restricted by the access policy" in response.json()["blocked_reason"]
    assert "revenue" not in response.text


def test_server_schema_endpoints_hide_what_the_policy_hides(demo_db_url: str) -> None:
    app = create_app(
        database_url=demo_db_url,
        dialect="sqlite",
        blocked_tables=["invoices"],
        access_policy=AccessPolicy(blocked_columns={"customers": ["revenue"]}),
    )
    client = TestClient(app)

    schema = client.get("/schema").json()
    search = client.post("/search-schema", json={"query": "revenue invoices"}).json()

    assert [table["name"] for table in schema["tables"]] == ["customers"]
    assert "revenue" not in [column["name"] for column in schema["tables"][0]["columns"]]
    assert all(match["table"] != "invoices" for match in search)
    assert "revenue" not in str(search)


def test_public_sql_responses_keep_row_predicate_in_admin_audit(demo_db_url: str) -> None:
    predicate = "customer_name = 'Acme Corp'"
    app = create_app(
        database_url=demo_db_url,
        admin_token="test-admin",
        access_policy=AccessPolicy(row_filters={"customers": predicate}),
    )
    client = TestClient(app)
    sql = "SELECT id FROM customers"
    validate = client.post("/validate-sql", json={"sql": sql})
    executed = client.post("/execute-sql", json={"sql": sql})
    answer = client.post("/ask", json={"question": "How many customers are there?"})

    assert validate.json()["rewritten_sql"] == sql
    assert executed.json()["sql"] == sql
    assert executed.json()["rows"] == [{"id": 1}]
    assert answer.status_code == 200
    for response in (validate, executed, answer):
        assert response.status_code == 200
        assert predicate not in response.text
        assert "access_policy" not in response.text
        assert "policy_checks" not in response.text
    admin = client.get("/audit/recent", headers={"Authorization": "Bearer test-admin"})
    assert any(predicate in (entry.get("rewritten_sql") or "") for entry in admin.json())


def test_generate_sql_only_returns_a_validated_candidate(demo_db_url: str) -> None:
    from querypilot import QueryPilot
    from querypilot.core.types import GeneratedSQL

    class ReportGenerator:
        def generate(self, question, schema, max_rows):
            return GeneratedSQL(question=question, sql="SELECT revenue FROM customers")

    qp = QueryPilot.connect(
        demo_db_url,
        generator=ReportGenerator(),
        access_policy=AccessPolicy(blocked_columns={"customers": ["revenue"]}),
    )
    response = TestClient(create_app(qp)).post("/generate-sql", json={"question": "Customer report"})

    assert response.status_code == 200
    assert response.json()["sql"] is None
    assert "revenue" not in response.text


def test_rest_request_and_response_size_limits(demo_db_url: str, monkeypatch) -> None:
    from querypilot.connectors import sqlite
    from querypilot.server.app import _RequestBodyLimit

    monkeypatch.setattr(_RequestBodyLimit, "max_bytes", 128)
    monkeypatch.setattr(sqlite, "MAX_RESULT_BYTES", 128)
    client = TestClient(create_app(database_url=demo_db_url))

    assert client.post("/validate-sql", json={"sql": "SELECT id FROM customers"}).status_code == 200
    rejected = client.post("/ask", json={"question": "Customer names " * 12})
    assert rejected.status_code == 413
    assert "Customer names" not in rejected.text
    rejected = client.post("/execute-sql", json={"sql": "SELECT customer_name FROM customers"})
    assert rejected.status_code == 422
    assert "result is too large" in rejected.json()["detail"]


def test_model_request_budget_is_shared_by_http_requests(demo_db_url: str, monkeypatch) -> None:
    from querypilot.core import limits

    monkeypatch.setattr(limits, "_MAX_GENERATIONS_PER_MINUTE", 1)
    client = TestClient(create_app(database_url=demo_db_url))
    request = {"question": "How many customers are there?"}

    assert client.post("/generate-sql", json=request).status_code == 200
    assert client.post("/generate-sql", json=request).status_code == 429


def test_server_reports_truncation_and_upstream_failures(demo_db_url: str) -> None:
    from querypilot import QueryPilot

    qp = QueryPilot.connect(demo_db_url, max_rows=2)
    client = TestClient(create_app(querypilot=qp))
    body = client.post("/execute-sql", json={"sql": "SELECT customer_name FROM customers"}).json()
    assert body["truncated"] is True and body["row_count"] == 2

    def down(sql: str, *args, **kwargs):
        raise ConnectionResetError("connection reset by peer")

    qp.connector.execute_readonly = down
    response = client.post("/execute-sql", json={"sql": "SELECT customer_name FROM customers"})
    assert response.status_code == 503
    assert "not the problem" in response.json()["detail"]
