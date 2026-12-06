"""Results of the Databricks SQL MCP server (``system.ai.dbsql``, ``/api/2.0/mcp/sql``).

Its ``execute_sql`` and ``execute_sql_read_only`` tools start a statement and
return the Statement Execution API's JSON: ``statement_id`` and
``status.state``. A statement that is still ``PENDING`` or ``RUNNING`` is
finished by later ``poll_sql_result`` calls with that ``statement_id``. A
``FAILED`` statement carries the engine's error in ``status.error``, and a
``SUCCEEDED`` one its rows in ``result.data_typed_array`` and its columns in
``manifest.schema.columns``.

``parse_statement`` turns that JSON into what the rest of ``trace`` reads: the
engine's error message for a failure (so failure classes such as
``UNRESOLVED_COLUMN`` are recognised), and ``{"columns": [...], "rowCount": N}``
for a success, which keeps the header and row count but no row values.
See https://docs.databricks.com/aws/en/agents/mcp-tools/databricks-sql.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

PENDING_STATES = frozenset({"PENDING", "RUNNING"})
FAILED_STATES = frozenset({"FAILED", "CANCELED", "CANCELLED", "CLOSED"})


@dataclass(frozen=True)
class Statement:
    statement_id: str | None
    state: str
    # The text trace classifies: the error message, or {"columns", "rowCount"} JSON.
    text: str
    is_error: bool

    @property
    def pending(self) -> bool:
        return self.state in PENDING_STATES


def parse_statement(text: str) -> Statement | None:
    """The statement a Databricks SQL MCP result describes, or None for any other result."""
    head = text.lstrip()
    if not head.startswith("{") or '"status"' not in head[:20000]:
        return None
    try:
        payload = json.loads(head)
    except ValueError:
        return None
    status = payload.get("status") if isinstance(payload, dict) else None
    if not isinstance(status, dict) or not isinstance(status.get("state"), str):
        return None
    if "statement_id" not in payload and "manifest" not in payload and "result" not in payload:
        return None
    statement_id = payload.get("statement_id")
    statement_id = str(statement_id) if statement_id else None
    state = status["state"].upper()

    if state in FAILED_STATES:
        error = status.get("error") if isinstance(status.get("error"), dict) else {}
        message = str(error.get("message") or f"Statement {state.lower()}")
        code = error.get("error_code")
        text = f"{code}: {message}" if code and str(code) not in message else message
        return Statement(statement_id, state, text, True)
    if state in PENDING_STATES:
        return Statement(statement_id, state, "", False)

    manifest = payload.get("manifest") if isinstance(payload.get("manifest"), dict) else {}
    schema = manifest.get("schema") if isinstance(manifest.get("schema"), dict) else {}
    columns = [
        str(column["name"])
        for column in schema.get("columns") or []
        if isinstance(column, dict) and column.get("name") is not None
    ]
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    rows = result.get("data_typed_array")
    if rows is None:
        rows = result.get("data_array")
    count = result.get("row_count")
    if not isinstance(count, int):
        count = len(rows) if isinstance(rows, list) else manifest.get("total_row_count")
    summary: dict = {"columns": columns, "rowCount": count if isinstance(count, int) else None}
    if manifest.get("truncated"):
        summary["truncated"] = True
    return Statement(statement_id, state, json.dumps(summary), False)
