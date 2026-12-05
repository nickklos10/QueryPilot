"""Per-user identity: callers resolved to identities, each query run under the caller's policy."""
from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from querypilot import QueryPilot
from querypilot.access import (
    AccessPolicy,
    Identity,
    IdentityRegistry,
    MaskingRule,
    PolicyRule,
)
from querypilot.access.identity import DENY_POLICY
from querypilot.audit import AuditMetadata
from querypilot.core.types import GeneratedSQL
from querypilot.verified.approval import add_verified, propose_from_records
from querypilot.verified.store import VerifiedStore

FIXTURE = Path(__file__).parent / "fixtures" / "demo.db"
QUESTION = "Which customers do we have?"
SQL = "SELECT customer_name FROM customers ORDER BY customer_name"


class FixedGenerator:
    """Answers every question with the same SQL, so only the policy can change the rows."""

    def generate(self, question, context, max_rows):
        return GeneratedSQL(question=question, sql=SQL)


def registry(**overrides) -> IdentityRegistry:
    identities = {
        "alice": {"token": "tok-alice", "groups": ["sales"], "attributes": {"segment": "enterprise"}},
        "bob": {"token": "tok-bob", "groups": ["sales"], "attributes": {"segment": "smb"}},
        "carol": {"token": "tok-carol", "groups": ["finance"]},
    }
    policies = [
        {"name": "sales", "groups": ["sales"], "row_filters": {"customers": "segment = :user.segment"}},
        {"name": "finance", "users": ["carol"], "blocked_columns": {"customers": ["arr"]}},
    ]
    return IdentityRegistry(overrides.get("identities", identities), overrides.get("policies", policies))


@pytest.fixture()
def db_url(tmp_path: Path) -> str:
    path = tmp_path / "demo.db"
    shutil.copy(FIXTURE, path)
    return f"sqlite:///{path}"


@pytest.fixture()
def qp(db_url: str) -> QueryPilot:
    return QueryPilot.connect(db_url, generator=FixedGenerator(), identities=registry())


def names(rows: list[dict]) -> list[str]:
    return [row["customer_name"] for row in rows]


# --- the registry ----------------------------------------------------------------------


def test_tokens_resolve_identities_and_unknown_tokens_do_not() -> None:
    reg = registry()

    assert reg.by_token("tok-bob").name == "bob"
    assert reg.by_token("tok-bob").attributes == {"segment": "smb"}
    assert reg.by_token("tok-nobody") is None
    assert reg.by_token("") is None
    assert "tok-alice" not in repr(reg.settings["alice"])


def test_first_matching_rule_wins_and_unknown_callers_match_none() -> None:
    reg = registry(
        policies=[
            {"name": "carol-only", "users": ["carol"]},
            {"name": "finance", "groups": ["finance"]},
        ]
    )

    assert reg.policy_for(reg.get("carol")).name == "carol-only"
    assert reg.policy_for(Identity(name="dave", groups=["finance"])).name == "finance"
    assert reg.policy_for(reg.resolve("mallory")) is None
    assert reg.policy_for(None) is None


def test_registry_rejects_shared_tokens_reserved_names_and_bad_attribute_names() -> None:
    with pytest.raises(ValueError, match="share a token"):
        IdentityRegistry({"a": {"token": "same"}, "b": {"token": "same"}})
    with pytest.raises(ValueError, match="reserved"):
        IdentityRegistry(policies=[{"name": DENY_POLICY}])
    with pytest.raises(ValueError, match="Duplicate"):
        IdentityRegistry(policies=[{"name": "x"}, {"name": "x"}])
    with pytest.raises(ValueError, match="identifiers"):
        Identity(name="a", attributes={"tenant id; --": 1})


def test_combined_policy_is_the_stricter_of_both() -> None:
    base = AccessPolicy(
        allowed_columns={"customers": ["id", "customer_name", "arr"]},
        blocked_columns={"invoices": ["revenue"]},
        row_filters={"customers": "arr > 0"},
        masking_rules={"customers": {"customer_name": MaskingRule(mode="hash")}},
    )
    rule = AccessPolicy(
        allowed_columns={"Customers": ["customer_name", "segment"]},
        blocked_columns={"invoices": ["month"]},
        row_filters={"customers": "segment = 'smb'", "invoices": "revenue < 100"},
        masking_rules={"customers": {"customer_name": MaskingRule(mode="null")}},
    )

    combined = base.combine(rule)

    assert combined.allowed_columns == {"customers": ["customer_name"]}
    assert combined.blocked_columns == {"invoices": ["month", "revenue"]}
    assert combined.row_filters == {"customers": "(arr > 0) AND (segment = 'smb')", "invoices": "revenue < 100"}
    assert combined.masking_rules["customers"]["customer_name"].mode == "null"


def test_allowed_tables_intersect_and_an_empty_intersection_denies() -> None:
    from querypilot.core.config import QueryPilotConfig

    reg = IdentityRegistry(
        {"a": {}}, [{"name": "p", "users": ["a"], "allowed_tables": ["invoices"], "blocked_tables": ["churn_risk"]}]
    )

    narrowed = reg.scoped_config(QueryPilotConfig(allowed_tables=["customers", "invoices"]), reg.get("a"))
    disjoint = reg.scoped_config(QueryPilotConfig(allowed_tables=["customers"]), reg.get("a"))

    assert narrowed.allowed_tables == ["invoices"]
    assert narrowed.blocked_tables == ["churn_risk"]
    assert not narrowed.deny_all
    assert disjoint.deny_all


# --- the plan's tests ------------------------------------------------------------------


def test_two_identities_get_different_rows_for_the_same_question(qp: QueryPilot) -> None:
    alice = qp.as_user("alice").ask(QUESTION)
    bob = qp.as_user("bob").ask(QUESTION)

    assert alice.generated_sql == bob.generated_sql == SQL
    assert names(alice.rows) == ["Acme Corp", "Globex"]
    assert names(bob.rows) == ["Soylent"]
    # The value reaches the database as a bind parameter, not as SQL text.
    assert ":qp_user_segment" in alice.sql
    assert "enterprise" not in alice.sql
    assert alice.validation.parameters == {"qp_user_segment": "enterprise"}


def test_unknown_identity_gets_the_most_restrictive_policy(qp: QueryPilot) -> None:
    for caller in (qp, qp.as_user("mallory"), qp.as_user(None)):
        assert caller.config.policy_name == DENY_POLICY
        assert caller.visible_schema().tables == []
        validation = caller.validate_sql(SQL)
        assert not validation.valid
        assert validation.errors == ["No access policy grants this caller the table: customers"]
        with pytest.raises(ValueError):
            caller.ask(QUESTION)
        listed = caller.handle_tool_call("list_tables", {})
        assert listed["tables"] == []


def test_identity_attributes_cannot_inject_sql(qp: QueryPilot) -> None:
    hostile = [
        "x' OR '1'='1",
        "enterprise' OR segment <> '",
        "smb'; DROP TABLE customers; --",
        "1) OR (1=1",
    ]
    for value in hostile:
        attacker = Identity(name="eve", groups=["sales"], attributes={"segment": value})
        result = qp.as_user(attacker).execute_sql(SQL)
        assert result.rows == [], value
    # The table is still there and readable by a real caller.
    assert names(qp.as_user("bob").execute_sql(SQL).rows) == ["Soylent"]


def test_a_filter_naming_an_attribute_the_caller_lacks_refuses_the_query(db_url: str) -> None:
    reg = IdentityRegistry(
        {"dana": {"groups": ["ops"]}},
        [{"name": "ops", "groups": ["ops"], "row_filters": {"customers": "segment = :user.segment"}}],
    )
    dana = QueryPilot.connect(db_url, identities=reg).as_user("dana")

    validation = dana.validate_sql(SQL)

    assert not validation.valid
    assert "identity attribute 'segment' is not set" in validation.errors[0]
    payload = dana.handle_tool_call("run_sql", {"sql": SQL})
    assert payload["ok"] is False
    assert "segment = " not in json.dumps(payload)


def test_attributes_bind_by_type(db_url: str) -> None:
    reg = IdentityRegistry(
        {"big": {"attributes": {"min_arr": 100000, "flag": True}}},
        [{"name": "p", "users": ["big"], "row_filters": {"customers": "arr >= :user.min_arr AND :user.flag"}}],
    )
    rows = QueryPilot.connect(db_url, identities=reg).as_user("big").execute_sql(SQL).rows

    assert names(rows) == ["Acme Corp"]


# --- audit -----------------------------------------------------------------------------


def test_audit_actor_is_the_resolved_identity_not_a_claimed_one(qp: QueryPilot) -> None:
    spoofed = qp.as_user("bob").with_audit_metadata(AuditMetadata(actor="alice", session_id="s1"))

    spoofed.execute_sql(SQL)
    qp.as_user("carol").validate_sql("SELECT customer_name FROM customers")
    qp.validate_sql(SQL)

    records = qp.get_audit_records(3)
    assert [(r.actor, r.policy) for r in records] == [(None, DENY_POLICY), ("carol", "finance"), ("bob", "sales")]
    assert records[-1].session_id == "s1"


def test_without_identities_nothing_changes(db_url: str) -> None:
    plain = QueryPilot.connect(db_url)

    assert plain.identities is None
    assert plain.config.policy_name is None
    assert len(plain.execute_sql(SQL).rows) == 5
    # Request metadata still names the actor when no identity is resolved.
    plain.with_audit_metadata(AuditMetadata(actor="svc")).validate_sql(SQL)
    assert plain.get_audit_records(1)[0].actor == "svc"


def test_identity_without_registry_binds_its_attributes(db_url: str) -> None:
    client = QueryPilot.connect(db_url, access_policy=AccessPolicy(row_filters={"customers": "segment = :user.segment"}))

    assert names(client.as_user(Identity(name="m", attributes={"segment": "midmarket"})).execute_sql(SQL).rows) == [
        "Hooli",
        "Initech",
    ]
    assert not client.validate_sql(SQL).valid


def test_base_policy_still_applies_under_a_caller_policy(db_url: str) -> None:
    client = QueryPilot.connect(
        db_url,
        access_policy=AccessPolicy(row_filters={"customers": "arr > 100000"}),
        identities=registry(),
    )

    assert names(client.as_user("alice").execute_sql(SQL).rows) == ["Acme Corp"]
    carol = client.as_user("carol")
    assert not carol.validate_sql("SELECT arr FROM customers").valid
    assert len(carol.execute_sql(SQL).rows) == 1


# --- verified cache --------------------------------------------------------------------


def test_verified_entries_scoped_to_a_policy_answer_only_its_callers(qp: QueryPilot, tmp_path: Path) -> None:
    store = VerifiedStore(tmp_path / "verified.db")
    sales = qp.as_user("alice")
    add_verified(sales, store, QUESTION, SQL, policy="sales")
    qp.verified = store

    assert qp.as_user("bob").find_verified(QUESTION) is not None
    assert qp.as_user("carol").find_verified(QUESTION) is None
    assert qp.as_user("carol").verified_examples_for(QUESTION, 3) == []
    assert qp.as_user("alice").verified_examples_for(QUESTION, 3)[0].sql == SQL
    # The served SQL still runs under each caller's own filter.
    assert names(qp.as_user("bob").ask(QUESTION).rows) == ["Soylent"]


def test_one_entry_per_question_and_policy(tmp_path: Path, qp: QueryPilot) -> None:
    store = VerifiedStore(tmp_path / "verified.db")
    sales, carol = qp.as_user("alice"), qp.as_user("carol")
    add_verified(sales, store, QUESTION, SQL, policy="sales")
    add_verified(carol, store, QUESTION, "SELECT customer_name FROM customers", policy="finance")
    add_verified(sales, store, QUESTION, SQL + " LIMIT 1", policy="sales")

    entries = store.entries()
    assert sorted((entry.policy, entry.sql) for entry in entries) == [
        ("finance", "SELECT customer_name FROM customers"),
        ("sales", SQL + " LIMIT 1"),
    ]
    assert [entry.policy for entry in store.exact(QUESTION, policy="finance")] == ["finance"]
    assert store.exact(QUESTION) == []


def test_answers_imported_from_audit_keep_the_callers_policy(db_url: str, tmp_path: Path) -> None:
    reg = registry(
        policies=[
            {"name": "sales", "groups": ["sales"], "row_filters": {"customers": "segment = :user.segment"}},
            {"name": "finance", "users": ["carol"], "allowed_tables": ["customers"]},
        ]
    )
    qp = QueryPilot.connect(db_url, generator=FixedGenerator(), identities=reg)
    records = []
    for user in ("alice", "carol"):
        client = qp.as_user(user)
        client.ask(QUESTION if user == "alice" else "List customer names")
        records.append(client.get_audit_records(1)[0])
    store = VerifiedStore(tmp_path / "verified.db")

    proposed = propose_from_records(store, records, source="audit").proposed

    by_question = {entry.question: entry.policy for entry in proposed}
    # alice's answer was row-filtered, so it is not eligible; carol's was not.
    assert by_question == {"List customer names": "finance"}


def test_old_verified_files_gain_the_policy_column(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE verified_queries (
                id INTEGER PRIMARY KEY AUTOINCREMENT, question TEXT NOT NULL,
                normalized_question TEXT NOT NULL, sql TEXT NOT NULL,
                tables TEXT NOT NULL DEFAULT '[]', schema_fingerprint TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL, approved_by TEXT, approved_at TEXT, created_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual');
            INSERT INTO verified_queries (question, normalized_question, sql, status, created_at)
            VALUES ('q', 'q', 'SELECT 1', 'approved', '2026-01-01T00:00:00+00:00');
            """
        )
    store = VerifiedStore(path)

    assert [(entry.question, entry.policy) for entry in store.exact("q")] == [("q", None)]


# --- caches ----------------------------------------------------------------------------


def test_row_counts_for_the_fanout_check_are_kept_per_policy(qp: QueryPilot) -> None:
    alice, bob = qp.as_user("alice"), qp.as_user("bob")

    assert alice._table_row_count("customers") == 2
    assert bob._table_row_count("customers") == 1


# --- configuration ---------------------------------------------------------------------


def test_querypilot_yaml_identities_and_access_policies(tmp_path: Path, db_url: str, monkeypatch) -> None:
    pytest.importorskip("yaml")
    monkeypatch.setenv("ALICE_TOKEN", "from-env")
    config = tmp_path / "querypilot.yaml"
    config.write_text(
        f"""
database_url: {db_url}
identities:
  alice:
    token: ${{ALICE_TOKEN}}
    groups: [sales]
    attributes: {{segment: enterprise}}
access_policies:
  - name: sales
    groups: [sales]
    row_filters: {{customers: "segment = :user.segment"}}
"""
    )

    base = QueryPilot.from_config(config, generator=FixedGenerator())
    alice = QueryPilot.from_config(config, generator=FixedGenerator(), identity="alice")

    assert base.identities.by_token("from-env").name == "alice"
    assert base.config.deny_all
    assert names(alice.execute_sql(SQL).rows) == ["Acme Corp", "Globex"]


def test_unknown_config_keys_in_a_policy_rule_are_rejected() -> None:
    with pytest.raises(ValueError):
        PolicyRule(name="x", row_filter={"t": "1=1"})


def test_cli_user_flag(tmp_path: Path, db_url: str, capsys) -> None:
    pytest.importorskip("yaml")
    from querypilot.cli import main

    config = tmp_path / "querypilot.yaml"
    config.write_text(
        f"""
database_url: {db_url}
identities:
  bob: {{attributes: {{segment: smb}}}}
access_policies:
  - {{name: sales, users: [bob], row_filters: {{customers: "segment = :user.segment"}}}}
"""
    )

    assert main(["sql", "--config", str(config), "--user", "bob", "--json", SQL]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [row[0] if isinstance(row, list) else row["customer_name"] for row in payload["rows"]] == ["Soylent"]
    # No --user: an unknown caller, refused.
    assert main(["sql", "--config", str(config), SQL]) != 0
    assert "No access policy grants this user any table" in capsys.readouterr().err


# --- connectors ------------------------------------------------------------------------


def test_db_role_runs_set_local_role_on_postgres_only() -> None:
    from querypilot.connectors.sqlalchemy import SQLAlchemyConnector

    executed: list[tuple[str, dict | None]] = []

    class Connection:
        dialect = type(
            "Dialect",
            (),
            {
                "supports_server_side_cursors": False,
                "identifier_preparer": type(
                    "Prep", (), {"quote_identifier": staticmethod(lambda v: '"' + v.replace('"', '""') + '"')}
                )(),
            },
        )()
        connection = type("Fairy", (), {"dbapi_connection": object()})()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def begin(self):
            return type("Txn", (), {"rollback": lambda _self: None})()

        def execute(self, statement, params=None):
            executed.append((str(statement), params))
            return type(
                "Result",
                (),
                {
                    "__enter__": lambda s: s,
                    "__exit__": lambda s, *a: None,
                    "keys": lambda s: ["n"],
                    "__iter__": lambda s: iter([(1,)]),
                },
            )()

    connector = object.__new__(SQLAlchemyConnector)
    connector.timeout_seconds = 5
    connector.backend = "postgresql"
    connector.engine = type("Engine", (), {"connect": lambda _self: Connection()})()

    connector.execute_readonly("SELECT :qp_user_t AS n", {"qp_user_t": 7}, role='ana"lyst')

    assert executed == [
        ('SET LOCAL ROLE "ana""lyst"', None),
        ("SELECT :qp_user_t AS n", {"qp_user_t": 7}),
    ]
    connector.backend = "snowflake"
    with pytest.raises(ValueError, match="Postgres only"):
        connector.execute_readonly("SELECT 1", role="r")


def test_sqlite_identity_with_db_role_is_refused(db_url: str) -> None:
    reg = IdentityRegistry({"r": {"db_role": "reader"}}, [{"name": "p", "users": ["r"]}])

    with pytest.raises(ValueError, match="no roles"):
        QueryPilot.connect(db_url, identities=reg).as_user("r").execute_sql(SQL)


def test_identity_database_url_gets_its_own_connection(db_url: str, tmp_path: Path) -> None:
    other = tmp_path / "other.db"
    with sqlite3.connect(other) as conn:
        conn.executescript(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, customer_name TEXT NOT NULL, arr INTEGER NOT NULL,"
            " revenue INTEGER NOT NULL, segment TEXT NOT NULL);"
            "INSERT INTO customers VALUES (1, 'Own Co', 1, 1, 'smb');"
        )
    reg = IdentityRegistry({"o": {"database_url": f"sqlite:///{other}"}}, [{"name": "p", "users": ["o"]}])
    client = QueryPilot.connect(db_url, identities=reg)

    own = client.as_user("o")

    assert names(own.execute_sql(SQL).rows) == ["Own Co"]
    assert own.connector is client.as_user("o").connector
    assert own.get_schema() is client.get_schema()
    assert "other.db" not in repr(reg.get("o"))


# --- servers: two users, one server ------------------------------------------------------


def test_fastapi_server_runs_each_request_as_the_token_identity(qp: QueryPilot) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from querypilot.server.app import create_app

    client = TestClient(create_app(qp, api_token="shared-token", admin_token="admin-token"))

    def run(token: str | None, path: str = "/execute-sql", body: dict | None = None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return client.post(path, headers=headers, json=body or {"sql": SQL, "metadata": {"actor": "alice"}})

    alice, bob = run("tok-alice"), run("tok-bob")
    assert alice.status_code == bob.status_code == 200
    assert names(alice.json()["rows"]) == ["Acme Corp", "Globex"]
    assert names(bob.json()["rows"]) == ["Soylent"]
    assert names(run("tok-alice", "/ask", {"question": QUESTION}).json()["rows"]) == ["Acme Corp", "Globex"]

    carol_schema = client.get("/schema", headers={"Authorization": "Bearer tok-carol"}).json()
    customers = next(t for t in carol_schema["tables"] if t["name"] == "customers")
    assert "arr" not in {column["name"] for column in customers["columns"]}

    # The shared token is an unidentified caller: the deny policy.
    shared = run("shared-token")
    assert shared.status_code == 400
    assert "No access policy grants this user any table" in shared.json()["detail"]
    assert client.get("/schema", headers={"Authorization": "Bearer shared-token"}).json()["tables"] == []
    assert run("not-a-token").status_code == 401
    assert run(None).status_code == 401

    audit = client.get("/audit/recent", headers={"Authorization": "Bearer admin-token"}).json()
    executed = [(r["actor"], r["policy"]) for r in audit if r["operation"] == "execute_sql"]
    # bob claimed actor "alice" in the request body; the audit names the token's identity.
    assert ("bob", "sales") in executed
    assert (None, DENY_POLICY) in executed


def test_fastapi_identity_tokens_alone_require_a_token(qp: QueryPilot) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from querypilot.server.app import create_app

    client = TestClient(create_app(qp))

    assert client.post("/execute-sql", json={"sql": SQL}).status_code == 401
    ok = client.post("/execute-sql", headers={"Authorization": "Bearer tok-bob"}, json={"sql": SQL})
    assert names(ok.json()["rows"]) == ["Soylent"]


def test_mcp_http_server_runs_each_call_as_the_token_identity(qp: QueryPilot) -> None:
    pytest.importorskip("mcp")
    from starlette.testclient import TestClient

    from querypilot.mcp.server import create_mcp_server

    server = create_mcp_server(qp)
    app_factory = server.streamable_http_app
    try:
        app = app_factory(stateless_http=True, json_response=True)
    except TypeError:  # mcp 1.x: HTTP options are constructor settings
        app = app_factory()
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    def call(client, token: str | None, sql: str = SQL):
        auth = {"Authorization": f"Bearer {token}"} if token else {}
        init = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        }
        first = client.post("/mcp", headers={**headers, **auth}, json=init)
        if first.status_code != 200:
            return first.status_code, None
        session = {"mcp-session-id": first.headers["mcp-session-id"]} if "mcp-session-id" in first.headers else {}
        response = client.post(
            "/mcp",
            headers={**headers, **auth, **session, "mcp-protocol-version": "2025-06-18"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run_sql", "arguments": {"sql": sql}}},
        )
        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else None
        if body is None:  # event stream
            line = next(line for line in response.text.splitlines() if line.startswith("data:"))
            body = json.loads(line[5:])
        return response.status_code, json.loads(body["result"]["content"][0]["text"])

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        alice_status, alice = call(client, "tok-alice")
        bob_status, bob = call(client, "tok-bob")
        assert alice_status == bob_status == 200
        assert [row[0] for row in alice["rows"]] == ["Acme Corp", "Globex"]
        assert [row[0] for row in bob["rows"]] == ["Soylent"]
        assert call(client, "nope")[0] == 401
        assert call(client, None)[0] == 401

    assert [(r.actor, r.policy) for r in qp.get_audit_records(2)] == [("bob", "sales"), ("alice", "sales")]


def test_mcp_stdio_server_acts_for_its_user(qp: QueryPilot) -> None:
    from querypilot.mcp.server import create_mcp_server

    class FakeServer:
        def __init__(self, *_args, **kwargs):
            self.kwargs = kwargs
            self.tools = {}

        def tool(self, name, **_kwargs):
            def register(function):
                self.tools[name] = function
                return function

            return register

    bob = create_mcp_server(qp.as_user("bob"), fastmcp_cls=FakeServer)
    rows = json.loads(bob.tools["run_sql"](SQL))["rows"]

    assert [row[0] for row in rows] == ["Soylent"]
    assert "token_verifier" in bob.kwargs  # HTTP clients would still need their own token


# --- the Postgres proxy ------------------------------------------------------------------


def test_proxy_reads_identity_attributes_from_session_settings() -> None:
    from querypilot.proxy.statements import setting_parameters, setting_values

    sql = "SELECT * FROM t WHERE a = :qp_user_tenant_id AND b = :qp_user_name AND c = :qp_user_flag AND d = :other"
    rewritten = setting_parameters(sql, {"qp_user_tenant_id": 7, "qp_user_name": "x' --", "qp_user_flag": False})

    assert rewritten == (
        "SELECT * FROM t WHERE a = CAST(current_setting('querypilot.qp_user_tenant_id') AS BIGINT) "
        "AND b = CAST(current_setting('querypilot.qp_user_name') AS TEXT) "
        "AND c = CAST(current_setting('querypilot.qp_user_flag') AS BOOLEAN) AND d = :other"
    )
    assert "x' --" not in rewritten
    assert setting_values({"tenant_id": 7, "flag": True, "name": "x' --"}) == [
        ("querypilot.qp_user_tenant_id", "7"),
        ("querypilot.qp_user_flag", "true"),
        ("querypilot.qp_user_name", "x' --"),
    ]


def test_proxy_statement_policy_binds_the_session_identity() -> None:
    from querypilot.core.config import QueryPilotConfig
    from querypilot.core.types import ColumnSchema, DatabaseSchema, TableSchema
    from querypilot.proxy.statements import StatementPolicy

    schema = DatabaseSchema(
        dialect="postgres",
        tables=[
            TableSchema(
                name="orders",
                schema_name="public",
                columns=[ColumnSchema(name="id", type="INTEGER"), ColumnSchema(name="tenant_id", type="INTEGER")],
            )
        ],
    )
    reg = IdentityRegistry(
        {"ann": {"attributes": {"tenant_id": 1}}},
        [{"name": "t", "users": ["ann"], "row_filters": {"orders": "tenant_id = :user.tenant_id"}}],
    )
    base = QueryPilotConfig(dialect="postgres", sample_values=0)

    def policy(config):
        return StatementPolicy(config, schema, catalog_relations=set(), data_schemas={"public"})

    ann = policy(reg.scoped_config(base, reg.get("ann"))).classify("SELECT id FROM orders")
    nobody = policy(reg.scoped_config(base, reg.resolve("mallory"))).classify("SELECT id FROM orders")

    assert ann.kind == "query"
    assert "current_setting('querypilot.qp_user_tenant_id') AS BIGINT" in ann.upstream_sql
    assert nobody.kind == "rejected"
    assert "No access policy grants this user any table" in nobody.message
