"""Native Foundry support: Ontology SQL tools, the foundry dialect, and schemas from the API."""
from __future__ import annotations

import json
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from querypilot.trace import classify
from querypilot.trace.foundry_api import FoundrySchemaFetcher
from querypilot.trace.foundry_sql import FOUNDRY_DIALECT
from querypilot.trace.guard import guard_sql
from querypilot.trace.schema_cache import (
    SOURCE_API,
    CachedColumn,
    CachedDataset,
    SchemaCache,
    parse_object_type,
    parse_schema_result,
)
from querypilot.trace.tools import (
    DEFAULT_QUERY_TOOLS,
    FOUNDRY_SQL_TOOL,
    ONTOLOGY_MCP_SQL_TOOL,
    ONTOLOGY_OBJECTS_TOOL,
    ONTOLOGY_SQL_TOOL,
    ToolRegistry,
    objects_sql,
)

FIXTURES = Path(__file__).parent / "fixtures" / "foundry"
RID = "ri.foundry.main.dataset.11111111-2222-3333-4444-555555555555"
PATH = "/Acme/CRM/accounts"
OBJECT_RID = "ri.ontology.main.object-type.5d1e2f3a-4b5c-6d7e-8f90-a1b2c3d4e5f6"


def recorded_schema() -> dict:
    return json.loads((FIXTURES / "get_schema.json").read_text())


class FakeTransport:
    """Serves recorded Foundry API bodies; records the URLs asked for."""

    def __init__(self, bodies: dict[str, object]) -> None:
        self.bodies = bodies
        self.urls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def __call__(self, url: str, headers: dict[str, str], timeout: float):
        self.urls.append(url)
        self.headers.append(headers)
        for fragment, body in self.bodies.items():
            if fragment in url:
                if isinstance(body, Exception):
                    raise body
                return body
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)


def fetcher_for(bodies: dict[str, object]) -> tuple[FoundrySchemaFetcher, FakeTransport]:
    transport = FakeTransport(bodies)
    return FoundrySchemaFetcher("acme.palantirfoundry.com", "secret-token", transport=transport), transport


# --------------------------------------------------------------------------- the API fetcher


def test_recorded_get_schema_response_parses() -> None:
    fetcher, transport = fetcher_for({f"/datasets/{RID}/getSchema": recorded_schema()})
    dataset = fetcher.fetch(RID)
    assert dataset is not None
    assert dataset.key == RID and dataset.source == SOURCE_API
    assert [c.name for c in dataset.columns] == ["account_id", "account_name", "arr_usd", "renewal_date", "updated_at"]
    assert dataset.columns[2].type == "DOUBLE" and dataset.columns[2].description == "Annual recurring revenue"
    assert dataset.transaction == "ri.foundry.main.transaction.0000018f-1c2d-3e4f-a5b6-c7d8e9f00a1b"
    assert transport.urls == [f"https://acme.palantirfoundry.com/api/v2/datasets/{RID.replace('.', '.')}/getSchema"]
    assert transport.headers[0]["Authorization"] == "Bearer secret-token"


def test_fetch_by_path_resolves_the_rid_first() -> None:
    fetcher, transport = fetcher_for(
        {
            "/filesystem/resources/getByPath": {"rid": RID, "path": PATH, "type": "FOUNDRY_DATASET"},
            f"/datasets/{RID}/getSchema": recorded_schema(),
        }
    )
    dataset = fetcher.fetch(PATH)
    assert dataset is not None and dataset.key == RID and dataset.path == PATH
    assert "getByPath?path=%2FAcme%2FCRM%2Faccounts" in transport.urls[0]


def test_fetch_failures_return_none_without_leaking_the_token() -> None:
    fetcher, _ = fetcher_for({"getSchema": urllib.error.URLError("connection refused")})
    assert fetcher.fetch(RID) is None
    assert fetcher.errors and all("secret-token" not in error for error in fetcher.errors)
    # Names the API cannot look up are not tried.
    assert fetcher.fetch("accounts") is None and fetcher.calls == 1
    # A body without a schema is not a schema.
    empty, _ = fetcher_for({"getSchema": {"schema": {"fieldSchemaList": []}}})
    assert empty.fetch(RID) is None


def test_from_env_needs_host_and_token() -> None:
    assert FoundrySchemaFetcher.from_env({}) is None
    assert FoundrySchemaFetcher.from_env({"FOUNDRY_HOST": "acme.palantirfoundry.com"}) is None
    fetcher = FoundrySchemaFetcher.from_env({"FOUNDRY_HOST": "acme.palantirfoundry.com/", "FOUNDRY_TOKEN": "t"})
    assert fetcher is not None and fetcher.base_url == "https://acme.palantirfoundry.com"


# --------------------------------------------------------------------------- the guard with a fetcher


def stale_entry(**overrides) -> CachedDataset:
    values = {
        "key": RID,
        "path": PATH,
        "columns": [CachedColumn("account_id"), CachedColumn("account_name")],
        "source": "schema_tool",
        "updated_at": (datetime.now(UTC) - timedelta(days=30)).isoformat(),
    }
    values.update(overrides)
    return CachedDataset(**values)


def test_cache_miss_fetches_the_schema_before_the_first_query() -> None:
    cache = SchemaCache()
    fetcher, _ = fetcher_for({"getSchema": recorded_schema()})
    decision = guard_sql(f"SELECT account_id, arr FROM `{RID}`", cache, fetcher=fetcher)
    assert decision.denied and decision.rule == "schema" and "arr_usd" in decision.reason
    assert decision.fetched == [RID] and decision.cache_changed
    assert cache.lookup(RID).source == SOURCE_API

    # The guard replaces --require-schema: no schema tool call is needed first.
    fine = guard_sql(f"SELECT account_id FROM `{RID}` LIMIT 10", cache, require_schema=True, fetcher=fetcher)
    assert not fine.denied and fine.checked_columns


def test_stale_cache_entry_is_refreshed_not_used_to_block() -> None:
    cache = SchemaCache({RID: stale_entry()})
    sql = f"SELECT account_id, arr_usd FROM `{RID}`"
    # Without the API the stale entry blocks a valid query (arr_usd was added since).
    assert guard_sql(sql, cache).denied

    fetcher, transport = fetcher_for({"getSchema": recorded_schema()})
    decision = guard_sql(sql, cache, fetcher=fetcher)
    assert not decision.denied and decision.checked_columns
    assert decision.fetched == [RID] and len(transport.urls) == 1
    refreshed = cache.lookup(PATH)
    assert refreshed.source == SOURCE_API and refreshed.path == PATH
    assert "arr_usd" in {c.name for c in refreshed.columns}


def test_freshly_fetched_schema_is_trusted_without_refetching() -> None:
    fresh = stale_entry(source=SOURCE_API, updated_at=datetime.now(UTC).isoformat())
    cache = SchemaCache({RID: fresh})
    fetcher, transport = fetcher_for({"getSchema": recorded_schema()})
    decision = guard_sql(f"SELECT arr_usd FROM `{RID}`", cache, fetcher=fetcher)
    assert decision.denied and decision.rule == "schema"
    assert transport.urls == []


def test_failed_fetch_fails_open_and_is_not_retried_at_once() -> None:
    cache = SchemaCache()
    fetcher, transport = fetcher_for({"getSchema": TimeoutError("timed out")})
    first = guard_sql(f"SELECT nope FROM `{RID}`", cache, fetcher=fetcher)
    assert not first.denied and not first.checked_columns and first.cache_changed
    assert cache.recently_failed(RID, 60)
    guard_sql(f"SELECT nope FROM `{RID}`", cache, fetcher=fetcher)
    assert len(transport.urls) == 1


def test_fetch_failures_survive_a_save(tmp_path) -> None:
    cache = SchemaCache({RID: stale_entry(aliases=["accounts"])})
    cache.record_failure("/Acme/CRM/missing")
    cache.save(tmp_path / "cache.json")
    loaded = SchemaCache.load(tmp_path / "cache.json")
    assert loaded.recently_failed("/Acme/CRM/missing", 60)
    assert loaded.lookup("ACCOUNTS").key == RID


# --------------------------------------------------------------------------- the foundry dialect


def test_if_rule_fires_only_in_the_foundry_dialect() -> None:
    sql = "SELECT IF(arr > 0, 'paying', 'free') AS tier FROM accounts LIMIT 10"
    assert not guard_sql(sql, SchemaCache(), dialect="spark").denied
    decision = guard_sql(sql, SchemaCache(), dialect=FOUNDRY_DIALECT)
    assert decision.denied and decision.rule == "ontology_sql"
    assert "CASE WHEN" in decision.reason
    assert decision.rewritten_sql is not None and "IF(" not in decision.rewritten_sql.upper()
    assert "CASE WHEN arr > 0 THEN 'paying' ELSE 'free' END" in decision.rewritten_sql
    assert not guard_sql(decision.rewritten_sql, SchemaCache(), dialect=FOUNDRY_DIALECT).denied


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT DATE(created_at) FROM t", "DATE_FORMAT"),
        ("SELECT CONCAT(a, b) FROM t", "||"),
        ("SELECT CONCAT_WS('-', a, b) FROM t", "||"),
        ("SELECT a FROM t EXCEPT ALL SELECT a FROM u", "EXCEPT"),
    ],
)
def test_ontology_sql_limits(sql: str, expected: str) -> None:
    decision = guard_sql(sql, SchemaCache(), dialect=FOUNDRY_DIALECT)
    assert decision.denied and decision.rule == "ontology_sql" and expected in decision.reason
    assert decision.rewritten_sql is None
    assert not guard_sql(sql, SchemaCache(), dialect="spark").denied


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT DATE_FORMAT(created_at, 'yyyy-MM-dd') FROM t WHERE created_at >= DATE '2026-01-01'",
        "SELECT a || '-' || b, 'IF(x) CONCAT(y)' AS note FROM t",
        "SELECT CASE WHEN a > 0 THEN 1 ELSE 0 END FROM t EXCEPT SELECT 1 FROM u",
    ],
)
def test_supported_ontology_sql_is_allowed(sql: str) -> None:
    assert not guard_sql(sql, SchemaCache(), dialect=FOUNDRY_DIALECT).denied


# --------------------------------------------------------------------------- tools and object types


def test_ontology_tools_are_query_tools() -> None:
    names = {spec.name for spec in DEFAULT_QUERY_TOOLS}
    assert {ONTOLOGY_SQL_TOOL, ONTOLOGY_MCP_SQL_TOOL, ONTOLOGY_OBJECTS_TOOL} <= names
    registry = ToolRegistry.from_args([])
    spec = registry.query_spec("mcp__bob-lifespeak__ontology-sql")
    assert spec is not None and spec.dialect == FOUNDRY_DIALECT
    assert spec.query_sql({"sqlQuery": "SELECT 1"}) == "SELECT 1"
    objects = registry.query_spec(ONTOLOGY_OBJECTS_TOOL)
    assert objects.query_sql({"objectTypeId": "acme.account", "propertyIds": ["arr"]}) == (
        "SELECT `arr` FROM `acme.account`"
    )


def test_objects_sql() -> None:
    assert objects_sql({"objectTypeId": "acme.account", "includeAllProperties": True}) == (
        "SELECT * FROM `acme.account`"
    )
    assert objects_sql({"objectTypeId": "a", "propertyIds": ["x`y", "z"]}) == "SELECT `xy`, `z` FROM `a`"
    assert objects_sql({"propertyIds": ["x"]}) is None


def test_object_type_schema_parses_and_guards_both_tools() -> None:
    text = (FIXTURES / "object_type.json").read_text()
    dataset = parse_schema_result(text)
    assert dataset is not None and dataset.columns == parse_object_type(text).columns
    assert dataset.key == OBJECT_RID and dataset.display_name == "Account"
    names = [c.name for c in dataset.columns]
    assert names == ["accountId", "account_id", "accountName", "account_name", "arr"]
    assert dataset.columns[0].type == "STRING" and dataset.columns[-1].type == "DOUBLE"

    cache = SchemaCache()
    cache.add(dataset)
    sql = f"SELECT accountName, arr FROM `{OBJECT_RID}` LIMIT 5"
    assert not guard_sql(sql, cache, dialect=FOUNDRY_DIALECT).denied
    bad = guard_sql(f"SELECT acountName FROM `{OBJECT_RID}`", cache, dialect=FOUNDRY_DIALECT)
    assert bad.denied and "accountName" in bad.reason
    # query_ontology_objects names the type by id and properties by id.
    by_id = objects_sql({"objectTypeId": "acme.account", "propertyIds": ["account_nam"]})
    decision = guard_sql(by_id, cache, dialect=FOUNDRY_DIALECT)
    assert decision.denied and "account_name" in decision.reason


# --------------------------------------------------------------------------- classification


def test_ontology_errors_classify() -> None:
    palantir = (
        'Failed to fetch 400 {"errorCode":"INVALID_ARGUMENT","errorName":"QueryParseError",'
        '"parameters":{"errorMessage":"Column \'acount\' not found in any table"}}'
    )
    assert classify.classify_output(palantir).error_class == classify.UNRESOLVED_COLUMN
    mcp = (
        "Failed to execute SQL query: RemoteException: INVALID_ARGUMENT (QueryParseError) with instance ID x: "
        "{errorMessage=Column 'arr_us' not found in any table}"
    )
    assert classify.classify_output(mcp).error_class == classify.UNRESOLVED_COLUMN
    missing = "Failed to execute SQL query: RemoteException: NOT_FOUND (OntologyObjectTypeNotFound)"
    assert classify.classify_output(missing).error_class == classify.UNKNOWN_TABLE
    not_found = classify.classify_output("Could not find object type with id acme.acount", is_error=True)
    assert not_found.error_class == classify.UNKNOWN_TABLE
    unsupported = (
        "Failed to execute SQL query: RemoteException: INVALID_ARGUMENT (QueryParseError): "
        "{errorMessage=Unsupported function: DATE}"
    )
    assert classify.classify_output(unsupported).error_class == classify.SQL_ANALYSIS


def test_ontology_results_have_headers_and_row_counts() -> None:
    palantir = json.dumps({"columns": ["accountId", "arr"], "rows": [["a", 1.0], ["b", 2.0]], "rowCount": 2})
    assert classify.result_header(palantir) == ["accountId", "arr"]
    assert classify.result_row_count(palantir) == 2
    outcome = classify.classify_output(palantir)
    assert outcome.status == classify.OK and outcome.row_count == 2

    mcp = 'Query returned 2 row(s): [{"accountId": "a", "arr": 1.0}, {"accountId": "b", "arr": 2.0}]'
    assert classify.result_header(mcp) == ["accountId", "arr"]
    assert classify.result_row_count(mcp) == 2
    truncated = '{"columns": ["accountId", "arr"], "rows": [["a", 1.0], ["b"'
    assert classify.result_header(truncated) == ["accountId", "arr"]
    assert classify.result_header("| a | b |\n|---|---|\n| 1 | 2 |") == ["a", "b"]


# --------------------------------------------------------------------------- hooks and the doctor


def test_guard_hook_fetches_schemas_with_a_token(tmp_path, monkeypatch) -> None:
    from querypilot.trace.hooks import HookOptions, run_hook

    monkeypatch.setenv("FOUNDRY_HOST", "acme.palantirfoundry.com")
    monkeypatch.setenv("FOUNDRY_TOKEN", "secret-token")
    transport = FakeTransport({"getSchema": recorded_schema()})
    monkeypatch.setattr("querypilot.trace.foundry_api._urllib_transport", transport)
    options = HookOptions(audit_log=tmp_path / "audit.jsonl", cache_path=tmp_path / "cache.json", guard=True)
    SchemaCache({RID: stale_entry()}).save(options.cache_path)
    payload = {
        "session_id": "s1",
        "tool_name": FOUNDRY_SQL_TOOL,
        "tool_use_id": "t1",
        "tool_input": {"sqlQuery": f"SELECT arr_usd FROM `{RID}` LIMIT 5", "rowLimit": 5},
    }
    # The cached entry predates arr_usd; the hook refetches instead of blocking.
    assert run_hook("pre", payload, options) is None
    assert SchemaCache.load(options.cache_path).lookup(RID).source == SOURCE_API
    assert transport.urls

    denied = run_hook("pre", {**payload, "tool_use_id": "t2", "tool_input": {
        "sqlQuery": f"SELECT arr FROM `{RID}` LIMIT 5", "rowLimit": 5}}, options)
    assert "arr_usd" in denied["hookSpecificOutput"]["permissionDecisionReason"]

    off = HookOptions(audit_log=options.audit_log, cache_path=tmp_path / "other.json", guard=True,
                      fetch_schemas=False)
    calls = len(transport.urls)
    assert run_hook("pre", {**payload, "tool_use_id": "t3"}, off) is None
    assert len(transport.urls) == calls and "--no-fetch-schemas" in off.cli_args()


def test_guard_hook_denies_if_in_ontology_sql(tmp_path) -> None:
    from querypilot.trace.hooks import HookOptions, run_hook

    options = HookOptions(audit_log=tmp_path / "audit.jsonl", cache_path=tmp_path / "cache.json", guard=True,
                          fetch_schemas=False)
    payload = {
        "session_id": "s1",
        "tool_name": "mcp__acme-ontology__ontology-sql",
        "tool_use_id": "t1",
        "tool_input": {"sqlQuery": "SELECT IF(arr > 0, 1, 0) AS paying FROM `Account`"},
    }
    reason = run_hook("pre", payload, options)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "CASE WHEN arr > 0 THEN 1 ELSE 0 END" in reason


def test_parse_since() -> None:
    from querypilot.trace.cli import parse_since

    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    assert parse_since("7d", now) == now - timedelta(days=7)
    assert parse_since("24h", now) == now - timedelta(hours=24)
    assert parse_since("2w", now) == now - timedelta(weeks=2)
    assert parse_since("2026-11-01", now) == datetime(2026, 11, 1, tzinfo=UTC)
    with pytest.raises(SystemExit):
        parse_since("last week", now)


def test_doctor_since_reports_only_the_window() -> None:
    from querypilot.trace.doctor import diagnose
    from querypilot.trace.transcript import QUERY, SCHEMA, ToolCall

    old, new = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)
    schema = ToolCall(call_id="s", tool="schema", kind=SCHEMA, started_at=old)
    schema.dataset = stale_entry(columns=[CachedColumn("account_id"), CachedColumn("arr_usd")])

    def query(call_id: str, sql: str, when: datetime, status: str = classify.OK) -> ToolCall:
        return ToolCall(call_id=call_id, tool="q", kind=QUERY, started_at=when, sql=sql, status=status)

    calls = [
        schema,
        query("q1", f"SELECT account_id FROM `{RID}`", old),
        query("q2", f"SELECT arr_usd FROM `{RID}`", new),
    ]
    report = diagnose(calls, since=datetime(2026, 11, 28, tzinfo=UTC))
    assert report.calls == 1 and report.since.startswith("2026-11-28")
    # The schema seen before the window still lets the guard check the window's query.
    assert report.guard.checked == 1 and report.guard.false_blocks == 0
    assert diagnose(calls).calls == 2


def test_doctor_replay_fetches_each_schema_once() -> None:
    from querypilot.trace.doctor import diagnose
    from querypilot.trace.transcript import QUERY, ToolCall

    fetcher, transport = fetcher_for({"getSchema": recorded_schema()})
    calls = [
        ToolCall(call_id=f"q{i}", tool="q", kind=QUERY, sql=f"SELECT account_id FROM `{RID}`", status=classify.OK)
        for i in range(3)
    ]
    report = diagnose(calls, fetcher=fetcher)
    assert report.guard.checked == 3 and report.guard.fetched_schemas == 1
    assert len(transport.urls) == 1


def test_validator_applies_ontology_sql_rules_in_the_foundry_dialect() -> None:
    from querypilot.core.config import QueryPilotConfig
    from querypilot.core.types import ColumnSchema, DatabaseSchema, TableSchema
    from querypilot.validation.validator import SQLValidator

    schema = DatabaseSchema(
        dialect=FOUNDRY_DIALECT,
        tables=[TableSchema(name="accounts", columns=[ColumnSchema(name="arr", type="DOUBLE")])],
    )
    sql = "SELECT IF(arr > 0, 1, 0) AS paying FROM accounts"
    foundry = SQLValidator(QueryPilotConfig(dialect=FOUNDRY_DIALECT)).validate(sql, schema)
    assert not foundry.valid and any("CASE WHEN" in error for error in foundry.errors)
    assert any(check.name == "dialect_support" and not check.passed for check in foundry.policy_checks)
    spark = SQLValidator(QueryPilotConfig(dialect="spark")).validate(sql, schema.model_copy(update={"dialect": "spark"}))
    assert spark.valid, spark.errors


def test_time_budget_stops_fetching_without_recording_failures(monkeypatch) -> None:
    clock = iter(range(0, 100, 10))
    monkeypatch.setattr("querypilot.trace.foundry_api.time.monotonic", lambda: next(clock))
    transport = FakeTransport({"getSchema": TimeoutError("slow")})
    fetcher = FoundrySchemaFetcher("acme.palantirfoundry.com", "t", transport=transport, budget=10)
    other = RID.replace("5555", "6666")
    cache = SchemaCache()
    guard_sql(f"SELECT a FROM `{RID}` JOIN `{other}` USING (a)", cache, fetcher=fetcher)
    assert fetcher.exhausted and len(transport.urls) == 1
    # The first ref failed; the second was never tried, so it is not marked failed.
    assert cache.recently_failed(RID, 60) and not cache.recently_failed(other, 60)
