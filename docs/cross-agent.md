# One workflow across Claude Code, Codex, Databricks SQL and Foundry

QueryPilot sits between a coding agent and the data in two ways, and both work the same in Claude Code and Codex:

1. **QueryPilot is the agent's SQL tool.** The agent talks to `querypilot mcp`. Every query is validated, capped and audited before it reaches the database.
2. **The agent keeps its own SQL tool.** For example, Databricks' managed SQL MCP server or Palantir's Foundry MCP. QueryPilot's hooks check each query before it runs and log each result after.

You can run both at once. The offline version of this walkthrough is [`examples/08_cross_agent.py`](../examples/08_cross_agent.py). It replays one Databricks SQL session through the hooks with Claude Code's payloads and then with Codex's, and prints the same decisions for both.

```bash
python examples/08_cross_agent.py
```

## 1. QueryPilot as the SQL tool (Databricks)

Install the Databricks extra and keep the connection URL, which carries a token, in the environment:

```bash
pip install 'querypilot[mcp,databricks]'
export QUERYPILOT_DATABASE_URL='databricks://token:<personal-access-token>@<workspace-host>?http_path=<warehouse-http-path>&catalog=main&schema=default'
```

Print the client config. A URL with a token is never written into it.

```bash
querypilot mcp-config claude-code --db "$QUERYPILOT_DATABASE_URL"
querypilot mcp-config codex --db "$QUERYPILOT_DATABASE_URL"
```

- **Claude Code:** run the printed `claude mcp add` command. The server reads `QUERYPILOT_DATABASE_URL` from the environment Claude Code starts it in.
- **Codex:** paste the printed table into `~/.codex/config.toml`, or into `.codex/config.toml` in a trusted project. It holds `env_vars = ["QUERYPILOT_DATABASE_URL"]`, so Codex forwards the variable from its own environment instead of storing the token.

In either agent, ask *"What were the top 5 customers by invoice total last quarter?"* The agent calls `list_tables`, `describe_table` and `run_sql`. Then:

- A write is refused before it reaches the warehouse.
- `EXPLAIN COST` caps the scan when `cost_guard.max_bytes_scanned` is set.
- Every result says whether rows were cut (`truncated`).
- Failures carry a `kind`: `upstream` for a suspended warehouse or an expired token, never "fix your SQL".

## 2. The agent's own Databricks SQL tool, guarded by hooks

Databricks' SQL MCP server (`https://<workspace-host>/ai-gateway/mcp-services/system.ai.dbsql`) "permits reads and writes by default" ([docs](https://docs.databricks.com/aws/en/agents/mcp-tools/databricks-sql)). Connect it in the agent under a name that contains `databricks`, following Databricks' coding-agent setup guide.

- **Claude Code:** an HTTP MCP server named `databricks`.
- **Codex:** in `config.toml`:

```toml
[mcp_servers.databricks]
url = "https://<workspace-host>/ai-gateway/mcp-services/system.ai.dbsql"
# then: codex mcp login databricks   (or bearer_token_env_var = "DATABRICKS_TOKEN")
```

Then install the hooks:

```bash
querypilot hooks install --guard                  # Claude Code: ~/.claude/settings.json
querypilot hooks install --agent codex --guard    # Codex: ~/.codex/hooks.json; then trust them in /hooks
```

The built-in Databricks profile maps `execute_sql` and `execute_sql_read_only` (the `query` input, Databricks SQL) and `poll_sql_result` on any server whose name contains `databricks`. A server named otherwise is mapped with `--tool 'mcp__<name>__execute_sql=query:databricks'`.

| Step in the session | What QueryPilot does |
|---|---|
| `execute_sql_read_only`: `SELECT * FROM main.sales.invoices LIMIT 5` returns `PENDING` | nothing logged yet: the statement is still running |
| `poll_sql_result` returns `SUCCEEDED` | logs the query once, under the original call, with its row count and latency. The guard remembers the table's columns. |
| `execute_sql`: `SELECT SUM(amount) ...` | denied before it runs: *Column 'amount' does not exist; did you mean invoices.amount_usd?* |
| `execute_sql`: `DELETE FROM main.sales.invoices` | denied: `execute_sql` can write, so the guard lets only one read-only statement (SELECT, SHOW, DESCRIBE) through it |
| the corrected query, then its poll | allowed, and logged when the poll finishes |

A statement that fails reaches the audit log with the engine's error class, for example `UNRESOLVED_COLUMN`, so `querypilot trace doctor` reports it like any other failure. Set `disallow_writes` in Databricks' `system.ai.dbsql_policy` as well: the hooks are a guardrail, and the server policy is the boundary.

## 3. Foundry, in the same hooks

The same `hooks install` covers Palantir's Foundry MCP. That includes dataset SQL, Ontology SQL and `query_ontology_objects`, checked against schemas fetched from Foundry's API when `FOUNDRY_HOST` and `FOUNDRY_TOKEN` are set. See [trace.md](trace.md).

## What differs between the agents

| | Claude Code | Codex |
|---|---|---|
| MCP config | `claude mcp add ...` | `[mcp_servers.querypilot]` in `config.toml` |
| Hooks file | `~/.claude/settings.json` (or project/local) | `$CODEX_HOME/hooks.json` or `.codex/hooks.json` |
| Hook trust | loaded on restart or `/hooks` | skipped until trusted in `/hooks` |
| Failed tool calls | `PostToolUseFailure` | `PostToolUse` with `isError` |
| Session import (`trace import`) | yes | no: Codex's transcript format is not stable, so the hooks log the calls |

Every audit record names its agent in `details.agent`, so one `trace doctor` report can cover both.
