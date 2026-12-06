"""The Databricks SQL MCP profile in trace and hooks, and the cross-agent demo.

The Databricks SQL MCP server (``system.ai.dbsql``) has ``execute_sql`` (reads
and writes), ``execute_sql_read_only`` and ``poll_sql_result``. Statements run
asynchronously: a query's result can arrive in a later poll. See
https://docs.databricks.com/aws/en/agents/mcp-tools/databricks-sql.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from querypilot.trace.databricks import parse_statement
from querypilot.trace.guard import read_only_problem
from querypilot.trace.hooks import HookOptions, install_hooks, run_hook
from querypilot.trace.schema_cache import SchemaCache
from querypilot.trace.tools import ToolRegistry
from querypilot.trace.transcript import load_calls

ROOT = Path(__file__).resolve().parent.parent
TABLE = "main.sales.invoices"
COLUMNS = ["invoice_id", "customer_id", "amount_usd"]


def _statement(statement_id: str, state: str, **extra) -> str:
    payload = {"statement_id": statement_id, "status": {"state": state}, **extra}
    if state == "SUCCEEDED" and "manifest" not in extra:
        payload["manifest"] = {"schema": {"columns": [{"name": c} for c in COLUMNS]}, "total_row_count": 2}
        payload["result"] = {"data_typed_array": [{"values": []}, {"values": []}]}
    return json.dumps(payload)


def _failed(statement_id: str) -> str:
    error = {
        "error_code": "BAD_REQUEST",
        "message": "[UNRESOLVED_COLUMN.WITH_SUGGESTION] A column, variable, or function parameter with name "
        "`amount` cannot be resolved. Did you mean one of the following? [`amount_usd`]",
    }
    return _statement(statement_id, "FAILED", status={"state": "FAILED", "error": error})


# --------------------------------------------------------------------------- results


def test_parse_statement_states() -> None:
    done = parse_statement(_statement("s1", "SUCCEEDED"))
    assert (done.statement_id, done.pending, done.is_error) == ("s1", False, False)
    assert json.loads(done.text) == {"columns": COLUMNS, "rowCount": 2}

    assert parse_statement(_statement("s2", "RUNNING")).pending
    failed = parse_statement(_failed("s3"))
    assert failed.is_error and "UNRESOLVED_COLUMN" in failed.text
    assert parse_statement(_statement("s4", "CANCELED")).text == "Statement canceled"


@pytest.mark.parametrize("text", ["|a|\n|-|\n|1|", '{"columns": ["a"], "rowCount": 1}', "{not json", '{"status": 1}'])
def test_other_results_are_not_statements(text: str) -> None:
    assert parse_statement(text) is None


def test_registry_maps_databricks_servers_by_name() -> None:
    registry = ToolRegistry()
    for name in ("mcp__databricks__execute_sql", "mcp__my-databricks-sql__execute_sql"):
        spec = registry.query_spec(name)
        assert (spec.sql_field, spec.dialect, spec.read_only) == ("query", "databricks", True)
    assert registry.query_spec("mcp__databricks__execute_sql_read_only").read_only is False
    assert registry.query_spec("mcp__supabase__execute_sql") is None  # other servers' execute_sql
    assert registry.poll_field("mcp__databricks__poll_sql_result") == "statement_id"


# --------------------------------------------------------------------------- guard


@pytest.mark.parametrize(
    "sql", ["SELECT 1", f"SELECT * FROM {TABLE}", "SHOW TABLES IN main.sales", f"DESCRIBE {TABLE}", "WITH a AS (SELECT 1) SELECT * FROM a"]
)
def test_read_only_statements_pass(sql: str) -> None:
    assert read_only_problem(sql, "databricks") is None


@pytest.mark.parametrize(
    "sql",
    [
        f"DELETE FROM {TABLE}",
        f"INSERT INTO {TABLE} VALUES (1, 2, 3)",
        f"MERGE INTO {TABLE} t USING s ON t.invoice_id = s.invoice_id WHEN MATCHED THEN DELETE",
        f"CREATE TABLE x AS SELECT * FROM {TABLE}",
        f"OPTIMIZE {TABLE}",
        f"SELECT 1; DROP TABLE {TABLE}",
        f"SELECT * FROM {TABLE} FOR UPDATE",
        "",
    ],
)
def test_writes_fail_the_read_only_check(sql: str) -> None:
    assert read_only_problem(sql, "databricks")


def _options(tmp_path: Path, agent: str = "claude-code") -> HookOptions:
    return HookOptions(audit_log=tmp_path / "audit.jsonl", cache_path=tmp_path / "c.json", guard=True, agent=agent)


def _pre(tool: str, sql: str, options: HookOptions, call_id: str = "c1") -> dict | None:
    payload = {"session_id": "s", "tool_name": f"mcp__databricks__{tool}", "tool_use_id": call_id, "tool_input": {"query": sql}}
    return run_hook("pre", payload, options)


def test_guard_denies_writes_through_execute_sql_only(tmp_path) -> None:
    options = _options(tmp_path)
    out = _pre("execute_sql", f"DELETE FROM {TABLE} WHERE invoice_id = 1", options)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "it runs DELETE" in out["hookSpecificOutput"]["permissionDecisionReason"]
    [record] = [json.loads(line) for line in options.audit_log.read_text().splitlines()]
    assert record["details"]["guard_rule"] == "read_only"

    # Resending doesn't get a write through (only column denials can be overridden).
    assert _pre("execute_sql", f"DELETE FROM {TABLE} WHERE invoice_id = 1", options, "c2")
    assert _pre("execute_sql", f"SELECT invoice_id FROM {TABLE} LIMIT 5", options, "c3") is None
    # The read-only tool is enforced by the server itself.
    assert _pre("execute_sql_read_only", f"DELETE FROM {TABLE}", options, "c4") is None


# --------------------------------------------------------------------------- async results


def _post(tool: str, tool_input: dict, text: str, options: HookOptions, call_id: str, agent: str = "claude-code"):
    content = [{"type": "text", "text": text}]
    response = content if agent == "claude-code" else {"Ok": {"content": content, "isError": False}}
    payload = {"session_id": "s", "tool_name": f"mcp__databricks__{tool}", "tool_use_id": call_id,
               "tool_input": tool_input, "tool_response": response}
    return run_hook("post", payload, options)


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_a_running_statement_is_logged_when_its_poll_finishes(tmp_path, agent: str) -> None:
    options = _options(tmp_path, agent)
    sql = f"SELECT * FROM {TABLE} LIMIT 2"
    _post("execute_sql_read_only", {"query": sql}, _statement("st-1", "PENDING"), options, "c1", agent)
    assert not options.audit_log.exists()
    _post("poll_sql_result", {"statement_id": "st-1"}, _statement("st-1", "RUNNING"), options, "c2", agent)
    assert not options.audit_log.exists()
    _post("poll_sql_result", {"statement_id": "st-1"}, _statement("st-1", "SUCCEEDED"), options, "c3", agent)

    [call] = load_calls([options.audit_log])
    assert (call.call_id, call.status, call.row_count, call.sql) == ("c1", "ok", 2, sql)
    assert call.duration_ms is not None
    # SELECT * taught the guard the table's columns.
    assert [c.name for c in SchemaCache.load(options.cache_path).lookup(TABLE).columns] == COLUMNS

    # A poll for a statement that is no longer running is ignored.
    _post("poll_sql_result", {"statement_id": "st-1"}, _statement("st-1", "SUCCEEDED"), options, "c4", agent)
    assert len(options.audit_log.read_text().splitlines()) == 1


def test_a_failed_statement_keeps_its_failure_class(tmp_path) -> None:
    options = _options(tmp_path)
    sql = f"SELECT SUM(amount) FROM {TABLE}"
    _post("execute_sql", {"query": sql}, _statement("st-2", "PENDING"), options, "c1")
    _post("poll_sql_result", {"statement_id": "st-2"}, _failed("st-2"), options, "c2")
    [call] = load_calls([options.audit_log])
    assert (call.status, call.error_class) == ("error", "unresolved_column")


def test_a_statement_that_finishes_at_once_needs_no_poll(tmp_path) -> None:
    options = _options(tmp_path)
    _post("execute_sql_read_only", {"query": "SELECT 1"}, _statement("st-3", "SUCCEEDED"), options, "c1")
    [call] = load_calls([options.audit_log])
    assert call.status == "ok"


def test_transcript_import_joins_polls_to_their_query(tmp_path) -> None:
    def use(call_id: str, name: str, tool_input: dict) -> dict:
        return {"sessionId": "s", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": call_id, "name": f"mcp__databricks__{name}", "input": tool_input}]}}

    def result(call_id: str, text: str) -> dict:
        return {"sessionId": "s", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call_id, "content": [{"type": "text", "text": text}]}]}}

    transcript = tmp_path / "session.jsonl"
    lines = [
        use("u1", "execute_sql", {"query": f"SELECT SUM(amount) FROM {TABLE}"}),
        result("u1", _statement("st-9", "PENDING")),
        use("u2", "poll_sql_result", {"statement_id": "st-9"}),
        result("u2", _failed("st-9")),
        use("u3", "execute_sql", {"query": f"SELECT SUM(amount_usd) FROM {TABLE}"}),
        result("u3", _statement("st-10", "SUCCEEDED")),
    ]
    transcript.write_text("\n".join(json.dumps(line) for line in lines))
    calls = load_calls([transcript])
    assert [(c.call_id, c.status, c.error_class) for c in calls] == [
        ("u1", "error", "unresolved_column"),
        ("u3", "ok", None),
    ]


def test_installed_matchers_include_the_poll_tool(tmp_path) -> None:
    import re

    for agent in ("claude-code", "codex"):
        path = tmp_path / f"{agent}.json"
        install_hooks(path, HookOptions(audit_log=tmp_path / "a.jsonl", agent=agent))
        matcher = json.loads(path.read_text())["hooks"]["PostToolUse"][0]["matcher"]
        assert re.search(matcher, "mcp__databricks__poll_sql_result"), agent


# --------------------------------------------------------------------------- demo


def test_cross_agent_demo_makes_the_same_decisions_in_both_agents() -> None:
    out = subprocess.run(
        [sys.executable, str(ROOT / "examples" / "08_cross_agent.py")], capture_output=True, text=True, check=True
    ).stdout
    assert out.rstrip().endswith("Same decisions in both agents.")
    assert out.count("did you mean invoices.amount_usd") == 2
    assert out.count("it runs DELETE") == 2
