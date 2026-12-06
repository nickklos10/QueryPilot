"""08 - One guard, two agents: a Databricks SQL session in Claude Code and in Codex.

Run:
    python examples/08_cross_agent.py

No Databricks workspace, agent or API key needed. The script replays one agent
session against the Databricks SQL MCP server (``execute_sql``,
``execute_sql_read_only``, ``poll_sql_result``) through QueryPilot's hook
handler twice: once with the payloads Claude Code sends, once with Codex's. It
prints what the guard decided and what the audit log recorded at each step,
side by side. The two columns are the same, because both agents run the same
``querypilot hooks run`` command (``hooks install`` and
``hooks install --agent codex``).

The session:
1. ``SELECT *`` on a table. The statement is still running when the tool
   returns; a ``poll_sql_result`` call brings back the columns, which the guard
   remembers.
2. A query that names a column the table doesn't have: denied with "did you
   mean", before it reaches the warehouse.
3. A ``DELETE`` sent through ``execute_sql``, which can write: denied.
4. The corrected query: allowed, and logged once its poll finishes.

The real setup is in docs/cross-agent.md.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from querypilot.trace.hooks import HookOptions, run_hook

SERVER = "databricks"  # the name the MCP server is given in the agent's config
TABLE = "main.sales.invoices"
COLUMNS = ["invoice_id", "customer_id", "amount_usd", "issued_at"]


def _statement(statement_id: str, state: str, rows: int = 0) -> str:
    """The JSON text the Databricks SQL MCP server returns."""
    payload: dict = {"statement_id": statement_id, "status": {"state": state}}
    if state == "SUCCEEDED":
        payload["manifest"] = {"schema": {"columns": [{"name": name} for name in COLUMNS]}}
        payload["result"] = {"row_count": rows, "data_typed_array": []}
    return json.dumps(payload)


def _response(agent: str, text: str):
    """Claude Code sends the MCP result's content; Codex sends the whole call result."""
    content = [{"type": "text", "text": text}]
    return content if agent == "claude-code" else {"Ok": {"content": content, "isError": False}}


class Session:
    """Sends one agent's hook payloads to QueryPilot's hook handler."""

    def __init__(self, agent: str, workdir: Path) -> None:
        self.agent = agent
        self.options = HookOptions(
            audit_log=workdir / "audit.jsonl", cache_path=workdir / "cache.json", guard=True, agent=agent
        )
        self.calls = 0

    def _payload(self, tool: str, tool_input: dict, **extra) -> dict:
        base = {"session_id": f"{self.agent}-session", "tool_name": f"mcp__{SERVER}__{tool}", "tool_input": tool_input}
        if self.agent == "codex":
            base |= {"turn_id": "turn-1", "model": "gpt-5.5-codex", "permission_mode": "default", "cwd": "/work"}
        else:
            base |= {"transcript_path": f"/work/{self.agent}.jsonl", "cwd": "/work"}
        return base | extra

    def query(self, tool: str, sql: str) -> str:
        """PreToolUse; returns the guard's decision."""
        self.calls += 1
        call_id = f"call-{self.calls}"
        out = run_hook("pre", self._payload(tool, {"query": sql}, tool_use_id=call_id), self.options)
        if out:
            reason = out["hookSpecificOutput"]["permissionDecisionReason"]
            return "denied: " + reason.splitlines()[1].removeprefix("- ")
        return "allowed"

    def result(self, tool: str, sql: str, text: str) -> None:
        payload = self._payload(tool, {"query": sql}, tool_use_id=f"call-{self.calls}")
        run_hook("post", payload | {"tool_response": _response(self.agent, text)}, self.options)

    def poll(self, statement_id: str, text: str) -> None:
        self.calls += 1
        payload = self._payload("poll_sql_result", {"statement_id": statement_id}, tool_use_id=f"call-{self.calls}")
        run_hook("post", payload | {"tool_response": _response(self.agent, text)}, self.options)

    def logged(self) -> list[dict]:
        if not self.options.audit_log.is_file():
            return []
        return [json.loads(line) for line in self.options.audit_log.read_text().splitlines()]


def run(agent: str, workdir: Path) -> list[tuple[str, str]]:
    """The session's steps and, for each, what QueryPilot did."""
    session = Session(agent, workdir)
    steps: list[tuple[str, str]] = []

    def logged_since(before: int) -> str:
        new = session.logged()[before:]
        return "; ".join(f"logged {r['details']['status']}" + (f" ({r['row_count']} rows)" if r.get("row_count") is not None else "") for r in new) or "nothing logged yet"

    sql = f"SELECT * FROM {TABLE} LIMIT 5"
    decision = session.query("execute_sql_read_only", sql)
    session.result("execute_sql_read_only", sql, _statement("st-1", "PENDING"))
    steps.append(("1. SELECT * (statement still running)", f"{decision}; {logged_since(0)}"))
    before = len(session.logged())
    session.poll("st-1", _statement("st-1", "SUCCEEDED", rows=5))
    steps.append(("   poll_sql_result: SUCCEEDED", logged_since(before)))

    wrong = f"SELECT customer_id, SUM(amount) AS total FROM {TABLE} GROUP BY customer_id"
    steps.append(("2. query with a wrong column", session.query("execute_sql", wrong)))

    steps.append(("3. DELETE through execute_sql", session.query("execute_sql", f"DELETE FROM {TABLE}")))

    fixed = wrong.replace("SUM(amount)", "SUM(amount_usd)")
    decision = session.query("execute_sql", fixed)
    session.result("execute_sql", fixed, _statement("st-2", "RUNNING"))
    before = len(session.logged())
    session.poll("st-2", _statement("st-2", "SUCCEEDED", rows=3))
    steps.append(("4. corrected query, then poll", f"{decision}; {logged_since(before)}"))
    return steps


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        claude = run("claude-code", Path(tmp) / "claude-code")
        codex = run("codex", Path(tmp) / "codex")
    for (step, claude_out), (_, codex_out) in zip(claude, codex, strict=True):
        print(step)
        print(f"   Claude Code: {claude_out}")
        print(f"   Codex:       {codex_out}")
    print("\nSame decisions in both agents." if claude == codex else "\nThe agents differ.")


if __name__ == "__main__":
    main()
