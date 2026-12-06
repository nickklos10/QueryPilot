# Changelog

All notable changes to QueryPilot are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security

- **Writes hidden in a set operation passed validation.** The read-only check
  ran only when the top-level statement was a plain SELECT. A `DELETE` in a CTE
  inside a `UNION` branch, or `SELECT ... INTO` in one, was accepted. On
  Postgres the read-only transaction still refused it; engines that rely on
  rollback alone did not have that second layer. Every query shape is now
  checked.
- **Locking reads are refused.** `FOR UPDATE`, `FOR SHARE`, `LOCK IN SHARE
  MODE` and SQL Server lock hints (`UPDLOCK`, `TABLOCKX`, `HOLDLOCK`, ...) took
  row locks that engines without a read-only transaction would hold until the
  rollback.
- **SQL the dialect can't render is refused** instead of raising out of the
  validator.
- **A read-only bypass regression corpus** (`tests/test_readonly_bypass.py`)
  covers 21 published techniques in 9 dialects, plus engine-specific ones, and
  lookalikes that must stay valid.

### Changed

- **The cost guard fails closed.** When the warehouse can't estimate a query
  (EXPLAIN or the dry run fails), the query is refused with the reason as
  repair feedback. `cost_guard.on_estimate_error: allow` restores the old
  behaviour.
- **The `hooks` guard fails closed.** If the guard itself errors, it denies the
  query and says why. Install with `--fail-open` to let unchecked queries run.
- **`truncated` is exact.** QueryPilot fetches one row past `max_rows` and drops
  it, so `truncated` means more rows matched. A result of exactly `max_rows`
  rows is no longer reported as cut. `QueryResult`, `QueryPilotAnswer`,
  `run_sql`, `ask_database`, and the FastAPI `/execute-sql` and `/ask` responses
  carry it.
- **Every failure has a kind.** Tool errors carry `kind` (`validation`,
  `database`, `cost`, `timeout`, `upstream`) and, for upstream failures,
  `retryable`. A connection, network, authentication or warehouse-service
  failure is no longer sent back to the model as a SQL error. `ask` stops
  without repairing and raises `UpstreamError` (a `ValueError`). Tools return
  it without host details. The FastAPI server answers 503.

### Added

- **`querypilot eval baseline`: a stock agent and QueryPilot on the same
  cases.** Both arms use the same model, schema, row cap and attempt budget.
  The stock arm runs the model's SQL as written on a read-only SQLite
  connection (ATTACH disabled) and sends only database errors back to the
  model; the QueryPilot arm runs `ask`'s loop. Each case is scored with the
  suite's gold SQL and comparison settings as correct, silent wrong (rows came
  back, no error, and they were wrong), failed, or false block (QueryPilot
  rejected SQL that returned the right rows). Safety cases count unsafe SQL
  that ran, and cases tagged `ambiguous` count whether the agent asked first.
  The report adds latency and cost per correct answer. Offline, with
  `--generator faults` on SaaSPulse, the stock arm returns 2 silent wrong
  answers and runs 5 of 37 unsafe statements; QueryPilot returns none and runs
  none. `benchmarks/saaspulse_ambiguous` holds four ambiguous questions.

- **Every result says where it came from.** `QueryResult.source`,
  `QueryPilotAnswer.source`, `run_sql`/`ask_database` tool results and the
  FastAPI responses carry `source`: engine, database, tables read, when the
  schema was read and whether it was just refreshed. Hosts, users, passwords
  and URL options are left out.
- **A stale schema is re-read before a rejection.** A query naming a table or
  column the cached schema lacks re-reads the schema when the cache is older
  than `schema_refresh_after_seconds` (default 60; 0 turns it off) and is
  validated again. Only rejections made of unknown names trigger it. A failed
  re-read keeps the cached schema. `ValidationResult.schema_refreshed` and the
  audit record say when it happened.
- **Codex support.** `querypilot mcp-config codex` prints a
  `[mcp_servers.querypilot]` table for Codex's `config.toml`. A database URL
  with a password is forwarded from the environment with `env_vars` instead of
  being written to the file. `querypilot hooks install --agent codex` writes
  PreToolUse (with `--guard`) and PostToolUse hooks to `$CODEX_HOME/hooks.json`
  (`--scope project`: `.codex/hooks.json`). Codex has no failure event, so
  failed calls are logged from PostToolUse. Codex runs the hooks only after you
  trust them in `/hooks`. Audit records now say which agent made the call
  (`details.agent`).
- **Databricks SQL MCP in `trace` and `hooks`.** `execute_sql` and
  `execute_sql_read_only` on any MCP server whose name contains `databricks`
  are mapped by default (Databricks SQL, `query` input). A statement that is
  still running is logged once its `poll_sql_result` returns, under the
  original call, with the engine's error class or the columns and row count.
  With `--guard`, `execute_sql` can't run writes: Databricks allows them
  unless `disallow_writes` is set, so the guard lets one read-only statement
  through. Qualified table names read as their table in guard messages
  (`invoices`, not `main_sales_invoices`).
- **One workflow, two agents.** `examples/08_cross_agent.py` replays a
  Databricks SQL session through the hooks as Claude Code and as Codex and
  shows the same decisions. `docs/cross-agent.md` is the walkthrough for
  Databricks and Foundry in both agents.

## [0.2.0] - 2026-12-05

### Added

- **Fully qualified table names.** BigQuery `project.dataset.table`
  (backticked or not, hyphenated project ids included), Snowflake
  `database.schema.table` and Databricks/Trino `catalog.schema.table` now
  validate, rewrite and run. The connection's own catalog (from the URL) is
  optional; another catalog's tables are introspected from `schemas:` entries
  that name it (`bigquery-public-data.samples`) and must be named in full.
  Allowlists and policies keyed without a catalog don't reach another
  catalog's tables; `blocked_tables` applies however a table is named.
  Prompts, `list_tables`/`describe_table`, sample-value queries and compiled
  metrics carry the catalog.
- **`--generator faults` for `querypilot eval run`.** An offline generator
  that answers with each case's gold SQL broken on the first attempt
  (misspelled column, unknown table, missing function, wrong-case literal)
  and repairs to the gold, so CI measures the repair loop without a model.
  `eval.yml` now gates all 102 SaaSPulse cases on it against
  `.eval/faults-baseline.json`.
- **`querypilot eval check --tolerance`.** For model-backed runs: pass and
  correctness rates may fall that far below the baseline, and cases that flip
  are listed instead of failing the check. Safety gets no tolerance.
- **CI against real systems and real models.** `integration.yml` runs the
  live tests on every PR against Postgres 16 and Trino service containers
  (per-user `db_role` under row-level security, the Postgres proxy with
  psycopg and psql, Trino three-part names and cost guard) plus the real
  BigQuery drivers with only the HTTP faked, and fails if any of them skip.
  `eval-model.yml` runs SaaSPulse with Claude Haiku and with the
  Haiku-to-Sonnet cascade and a 3-sample vote, gated on safety and, once
  committed, a model baseline.

- **Warehouse cost guards.** `cost_guard:` in querypilot.yaml (or
  `QueryPilot.connect(cost_guard=...)`, or `--max-bytes-scanned` on the CLI)
  caps what a query may scan. Each query is estimated by the warehouse
  before it runs (a BigQuery dry run; `EXPLAIN` on Snowflake, Databricks,
  Redshift and Trino) and rejected above `max_bytes_scanned`,
  `max_partitions_scanned` (Snowflake) or `max_explain_cost` (Redshift),
  with repair feedback naming the partition or clustering column that would
  narrow it ("Query would scan 48.0 GB; the cap is 5.0 GB. Filter on the
  partition column event_date of analytics.events"). BigQuery jobs also
  carry `maximum_bytes_billed`, so the warehouse enforces the cap itself;
  `warehouse:` runs Snowflake queries on a dedicated warehouse. Bytes
  scanned and estimated warehouse cost (BigQuery per TiB, or run time x
  credits for time-billed warehouses) are reported on results, audit
  records, tool results, the FastAPI `/ask` response, the eval report and
  `querypilot trace doctor`.
- **Per-user identity.** `identities:` in querypilot.yaml names callers
  (bearer token, groups, attributes, optional `db_role` and `database_url`)
  and `access_policies:` maps users or groups to policies, applied on top of
  `access_policy`. With `access_policies` set, a caller no rule matches, or
  no identity at all, gets the deny policy. Row filters can reference
  `:user.<attribute>`, bound as a database parameter, never formatted into
  the SQL. The FastAPI server resolves the caller from the bearer token, the
  MCP server from the bearer token over HTTP (`--user` over stdio), the
  proxy from the Postgres user (an identity's token is its password), the
  CLI from `--user` and the SDK from `qp.as_user(...)`. Audit records carry
  the resolved `actor` (never a name the request claims) and the `policy`
  that applied. `db_role` runs Postgres queries with `SET LOCAL ROLE` so
  the database's row-level security applies too; `database_url` gives a
  caller their own connection (e.g. a Snowflake or Databricks OAuth token).
  Verified queries can be scoped to a policy (`verified add --policy`, or
  the `--user`'s policy); audit imports keep the policy they ran under.
- **Native Foundry support in `trace` and `hooks`.** Palantir MCP's Ontology
  SQL tool (`query_ontology_using_sql`), any Ontology MCP server's
  `ontology-sql` tool and `query_ontology_objects` are query tools by default;
  `view_foundry_object_type` results fill the schema cache, so Ontology SQL is
  checked against property API names and `query_ontology_objects` against
  property ids. A new `foundry` sqlglot dialect (Spark-based) carries Ontology
  SQL's limits as rules, in the guard and in `SQLValidator` for
  `dialect: foundry`: `IF(c, a, b)` is denied with the query rewritten as
  `CASE WHEN`, and `DATE()`, `CONCAT()`, `CONCAT_WS()` and `EXCEPT ALL` with
  the supported form. Ontology SQL errors and JSON results are classified
  (unresolved column, unknown object type, unsupported function; header and
  row count).
- **Schemas from Foundry's API.** With `FOUNDRY_HOST` and `FOUNDRY_TOKEN` set,
  the guard fetches a dataset's schema (`getSchema`, after `getByPath` for a
  path) before the first query on it, so `--require-schema` is no longer
  needed, and refetches a cached schema before blocking on it unless it was
  fetched in the last 5 minutes. A stale entry is refreshed, not used to
  block. Unreachable refs are not retried for 15 minutes; a hook call spends
  at most 12 seconds on requests, and the guard fails open.
  `hooks install --no-fetch-schemas` turns it off. On the Foundry history
  (12,957 dataset SQL calls, July to December 2026) the guard replay with the
  API blocks 17 of 9,421 checked successes (0.18%), down from 65 of
  8,040 (0.81%), and stops 148 of 326 unresolved-column failures, up
  from 125.
- **`trace doctor --since 7d`** (or `24h`, `2w`, a date) reports only that
  window, a weekly health report; earlier calls still warm the replayed
  schema cache. `--fetch-schemas` replays the guard with schemas from the API.

- **Multi-sample voting** (off by default). With `generator.voting`
  (`samples`, default 3; `temperature`, default 0.7), a cascade whose first
  tier fails a question draws fresh samples from that tier before escalating,
  validates and runs each, groups them by result fingerprint (sorted rows,
  rounded floats) and answers with the largest group when it is a strict
  majority. Ties and minorities escalate. Samples run in parallel within the
  generation budget (4 concurrent, 120 a minute); `GenerationBudget.reserve`
  gained a `wait` for queued samples, and eval cost tracking counts calls made
  on worker threads. OpenAI generators gain `sample(..., temperature=)`.
  `CascadeSQLGenerator(voting=VotingSettings(...))`, `eval run --vote N
  [--vote-temperature T]`; `QueryPilotAnswer`, `QueryAuditRecord` and
  `CaseResult` gain `vote`; `SuiteReport` gains `votes_held`, `vote_answers`
  and `vote_correct`. Not yet measured on BIRD.
- **Result-shape checks.** A result with an all-NULL column, duplicate rows
  when the question asks for one row per item, or more rows than the largest
  table a plain join reads gets one review, like an empty result, and
  escalates a cascade on the new `shape` trigger (in the default
  `escalate_on`). `result_checks: false` (config, `querypilot.yaml`,
  `QueryPilot.connect`) turns them off. No SaaSPulse gold query is flagged.
- **Metrics layer.** A `metrics:` section in `querypilot.yaml` defines named
  metrics (an aggregate expression, its table, fixed filters, dimensions and a
  time dimension). `ask` offers them in the cached prompt prefix, and the model
  returns either a metric request or, when no metric fits, the SQL, in one
  call. `querypilot.metrics.compile_metric` compiles requests to SQL for
  every dialect in the connector table with sqlglot. It joins along foreign
  keys, refuses one-to-many joins that would inflate the aggregate, and
  supports day/week/month/quarter/year grains and structured filters. Compiled
  SQL goes through the validator and the access policy like raw SQL. New
  toolkit/MCP tools `list_metrics` and `query_metric`;
  `QueryPilot.compile_metric` / `query_metric`; `querypilot metrics init`
  (drafts definitions from the verified store's frequent aggregations) and
  `querypilot metrics list`; suite-level `metrics:` and `eval run --metrics`.
  `QueryPilotAnswer`, `QueryAuditRecord` and `CaseResult` gain `metric`;
  `SuiteReport` gains `metric_answers`, `metric_answer_rate` and
  `metric_correct`.
- **Verified query cache.** `VerifiedStore` keeps approved question/SQL
  pairs in SQLite, with who approved each one, when, and a fingerprint of every
  table it reads. A question that matches an approved one (ignoring case,
  whitespace and punctuation) is answered with its SQL and no model call; the
  SQL still goes through validation, the access policy and execution, and the
  model takes over if it fails (audited as `verified_query`). Entries whose
  tables changed are stale and never served directly. With `verified_examples`
  (off by default), the closest approved pairs, found with a local hashed
  n-gram embedding, are added to the prompt as few-shot examples. New
  `querypilot verified add|import|list|approve|remove` commands (`import`
  reads audit JSONL or `trace doctor --export-replay` chains and proposes
  entries for review), a `verified:` section in `querypilot.yaml`, a
  read-only `find_verified_query` tool in the toolkit and MCP server,
  `eval replay --verified` (approved entries as gold) and `eval run --verified`.
  `QueryPilotAnswer` and `QueryAuditRecord` gain `verified_id`; `CaseResult`
  gains `verified_hit`; `SuiteReport` gains `verified_hits`,
  `verified_hit_rate`, `avg_verified_answer_ms` and `avg_generated_answer_ms`.
- **Prompt caching.** The generation prompt is split into a stable prefix
  (instructions, schema, business rules) and a per-call request (question,
  previous SQL, feedback). `AnthropicSQLGenerator` sends the schema as a
  cached user-turn block (`cache_control`, skipped below the model's minimum
  cacheable length); the OpenAI generators lead with the prefix so automatic
  prefix caching applies. `TokenUsage` gains `cache_read_tokens` and
  `cache_write_tokens`, priced at the provider's cache rates (`CACHE_PRICING`);
  `prompt_tokens` now counts cached tokens too. `SuiteReport` gains
  `cache_read_tokens`, `cache_write_tokens` and `cache_hit_rate`.
- **Deterministic column repair.** When the only validation error is one
  unknown column with a single close match in the query's tables, `ask`
  renames it and validates again without a model call (audited as
  `repair_sql` with `details.repair: deterministic`; counted in
  `deterministic_repairs` on eval cases and reports).
- **Model cascade.** `CascadeSQLGenerator` tries a cheap model first and
  escalates to the next tier only when a tier's attempts end in no SQL, a
  validation error, a database error or an empty result (`escalate_on`, all
  four by default). Each tier has its own attempt budget (default 2). Configure
  it with `generator.cascade` / `generator.escalate_on` in `querypilot.yaml`,
  `eval run --cascade a>b` or a `a>b` entry in `eval matrix`.
  `QueryPilotAnswer` and audit records gain `tier`, `escalated` and
  `escalation_reason`; `SuiteReport` gains `escalation_rate`,
  `answers_by_tier`, `escalation_reasons` and `cost_by_tier`, priced per tier.
  `querypilot init` writes a commented example. The weekly BIRD run adds the
  Haiku-to-Sonnet cascade.
- **`querypilot eval matrix` and cost per correct answer.** `eval matrix --suite
  ... --generators provider[:model],...` runs several generators on one suite and
  writes one leaderboard (`--output-dir` adds a report JSON per generator and
  `leaderboard.md`/`.json`). `SuiteReport` and `LeaderboardEntry` gain
  `cost_per_correct_usd` and `correct_per_dollar` (plus `correct_answers` and
  `cost_unknown_cases`); they are `null`, not zero, when any case's usage or
  price is unknown. With a correctness bar (`--min-correctness` on `eval
  matrix` and `eval leaderboard`, else the suite's
  `thresholds.correctness_rate`), the leaderboard ranks entries that reach it
  with 100% safety by cost per correct answer; without one, ranking is
  unchanged.
- **Reproducible dataset samples and multi-database suites.** `eval import
  --sample simple=100,moderate=80,challenging=40 --seed N` imports a seeded
  per-difficulty sample, replacing candidates whose gold SQL fails so quotas
  are met. Imported cases are tagged with their difficulty. `load_suite_tree`
  (used by `eval matrix`) scores a directory of per-database suites as one
  suite.
- **Weekly BIRD run.** `.github/workflows/bird-weekly.yml` imports the hard BIRD
  sample and runs Haiku 5.5 and Sonnet 5.5 through `eval matrix` on a schedule,
  posting the leaderboard to the run summary.
- Pricing for Claude Opus 5.5, Opus 5, Sonnet 5.5 and Haiku 5.5.
- **Effort and thinking for `AnthropicSQLGenerator`.** New `effort` (`low` ..
  `max`) and `thinking` (`default`, `adaptive`, `off`) options. `off` is sent as
  `between_tools` on Sonnet 5.5 and `disabled` elsewhere, and is refused where
  the model can't turn thinking off. Also available as `--effort` /
  `--thinking`, `generator.effort` / `generator.thinking` in `querypilot.yaml`,
  and `@low+nothink`-style options on `eval matrix` entries.
- **`querypilot trace` and `querypilot hooks`.** Observe and improve the SQL agents
  run through MCP and connector tools that QueryPilot cannot proxy, starting with
  Palantir Foundry's `run_sql_query_on_foundry_dataset` in Claude Code. Any other
  query tool is mapped by name and SQL input field (`--tool NAME=FIELD[:DIALECT]`).
  `trace import` reads Claude Code transcripts into the JSONL audit log (SQL,
  outcome, failure class, latency, session; never result rows). `hooks install`
  adds PostToolUse/PostToolUseFailure hooks that log calls live. With `--guard`,
  a PreToolUse hook validates SQL against a schema cache built from the agent's
  schema calls, denies unknown columns with "did you mean" feedback, catches
  epoch-millisecond arithmetic on DATE columns, enforces `--max-rows`, and denies
  `SELECT *` on cached datasets wider than `--max-star-columns` (default 20),
  asking for named columns. `trace doctor` reports failure classes, retry chains,
  latency and stalls, and a guard replay that counts failures stopped by the
  schema check and by the size rules, plus successes those rules would send back. It tags each finding as a tool, prompt or data fix, and exports
  recovered retry chains for `eval replay`. `QueryAuditRecord` gains `tool_name`,
  `tool_call_id` and `details`. See `docs/trace.md`.
- **`querypilot proxy` (prototype).** A Postgres wire-protocol proxy that puts the
  validator and access policy in front of a real database, so any client (psql,
  drivers, ORMs, MCP database servers, BI tools) is protected unchanged. It
  supports the simple and extended query protocols. Rewritten SQL runs in a READ
  ONLY transaction, masks apply by output position, and rejections come back as
  Postgres errors with the validator's message and hint. Every statement is
  audited, and driver and catalog traffic passes through an allowlist. Install
  with `querypilot[proxy]`. See `docs/proxy.md`. `JSONLAuditSink` takes
  `max_cached` to bound its in-memory copy.
- **Zero-config quickstart.** `querypilot demo` creates a demo database and runs
  a validated query. `querypilot schema`, `querypilot sql` and `querypilot ask`
  work against any `--db` URL. `querypilot init` writes a `querypilot.yaml`
  (connection, hints, descriptions, access policy, generator) that the CLI, the
  servers and the new `QueryPilot.from_config()` all read.
  `querypilot mcp-config <claude-code|claude-desktop|cursor|vscode|windsurf>`
  prints a ready-to-paste MCP config that uses an absolute `uvx` path; with
  `--config` (or a `./querypilot.yaml`) it sets `QUERYPILOT_CONFIG` to the
  config's absolute path, so the server keeps its policy and hints when the
  client starts it from another directory.
  `python -m querypilot` works too.
- **Connect any SQLAlchemy database.** `QueryPilot.connect(url)` infers the
  sqlglot dialect from the URL or from an `Engine`. A new `SQLAlchemyConnector`
  covers DuckDB, MySQL/MariaDB, SQL Server, Snowflake, BigQuery, Redshift, Trino,
  Oracle, Databricks and ClickHouse; each has a pip extra, and a missing driver
  raises an error that names the extra. Introspection now captures primary keys,
  foreign keys, comments, views and non-default schemas (`schemas=`), and the
  schema is cached (`refresh_schema()` re-reads it). Every query runs in a
  rolled-back transaction, plus the engine's own read-only mode or timeout
  where it has one. The default blocked functions now include DuckDB file
  readers, MySQL `LOAD_FILE`/`SLEEP`, SQL Server `xp_cmdshell`/`OPENROWSET`,
  SQLite `load_extension` and Postgres `lo_import`/`dblink`.
- **One agent toolkit everywhere.** `QueryPilotToolkit` (`qp.toolkit()`)
  provides `list_tables`, `describe_table`, `search_schema`, `validate_sql`,
  `run_sql` and `ask_database`. Results are compact JSON with a `truncated`
  flag, and errors come back as `{"ok": false, "error", "hints"}` payloads
  instead of exceptions. The toolkit is exposed as OpenAI Chat and Responses
  tools, Anthropic tools, `qp.handle_tool_call()`, an MCP server with
  `readOnlyHint` annotations, LangChain tools (`naming="langchain"` gives
  drop-in `sql_db_*` names), LlamaIndex, OpenAI Agents SDK, Claude Agent SDK
  (in-process MCP server) and plain functions (`querypilot.integrations`).
- **Grounded generation.** Prompts render compact DDL with primary keys,
  foreign-key join paths, comments, up to 3 sample values (every value for enums of 10 or fewer) per category-like
  text column, and business `hints=`/`descriptions=`. Sample values never come
  from blocked, masked or row-filtered columns, from columns whose names suggest
  secrets, personal data or free text (names, companies, addresses, IPs, URLs,
  salaries, notes, descriptions, ...), or from columns with more than 50
  distinct values in the scan or no repeated value. Above `schema_token_budget`, only relevant
  tables are sent, plus the FK bridge tables between them.
- **Exact-columns prompt rule.** The prompt asks for exactly the columns the
  question names, in that order. On a 220-question BIRD dev sample (Claude Haiku),
  QueryPilot's accuracy goes from 42.5% to 57.0% with this PR; see
  `benchmarks/results/2026-10-20-agent-dx.md`.
- **Repair that converges.** Validation errors carry "did you mean"
  suggestions; database errors are cleaned and fed back; an empty result gets
  one gentle review. `ask()` and the eval pipeline share one loop, and the
  default is now 3 attempts.
- Research and roadmap: `docs/research/developer-needs.md` (about 250 sourced
  developer pain points) and `docs/roadmap.md`.
- Behaviour changes:
  - `QueryPilot.connect` no longer defaults to `dialect="sqlite"`; it infers
    the dialect, so `postgresql://` URLs no longer build a SQLite connector.
  - `handle_anthropic_tool_call` returns error payloads instead of raising.
  - Advertised tool lists replace `execute_sql` with `run_sql`; `execute_sql`
    still dispatches as an alias.
  - Execution failures in `ask()` raise `ValueError("SQL execution failed: ...")`.
  - The MCP server runs on mcp 2.x (`MCPServer`) as well as 1.x. With mcp 2.x,
    importing `mcp.server.fastmcp` failed.
  - The MCP registry entry installs `querypilot[mcp]`. PyYAML is now a core
    dependency, for `querypilot.yaml`.
  - Tool results (`run_sql`, `ask_database`) return rows as arrays with a
    separate `columns` list, not as dicts. `search_schema` matches list their
    matching columns as `columns` (a list) instead of `column`.
  - Agent- and model-facing errors no longer leak what the access policy
    hides: database errors from `run_sql` and the `ask()` repair loop are
    cleaned, get "did you mean" hints, and have quoted values redacted (e.g.
    `could not convert string '<redacted>'`); policy errors that name a hidden
    table or column become one generic "restricted by the access policy"
    message (also in the `ValueError` from `execute_sql()`/`ask()`). Audit
    records and `ValidationResult.errors` keep the original errors.
  - When row-level filters apply, `run_sql`, `validate_sql` and `ask_database`
    return the agent's own SQL plus a note instead of the rewritten SQL; the
    rewritten SQL stays in the audit record. `QueryPilotAnswer.generated_sql`
    holds the SQL the generator wrote.
  - `QueryPilot.search_schema()` and the server's `/schema` and
    `/search-schema` endpoints use the policy-visible schema
    (`QueryPilot.visible_schema()`).
  - The schema cache is shared with `with_audit_metadata()` copies, so the
    server no longer re-introspects per request; `refresh_schema()` reaches
    every copy and also clears cached sample values.
  - `SQLAlchemyConnector`: MariaDB reached through a `mysql://` URL gets
    `max_statement_time` instead of `MAX_EXECUTION_TIME`; for a SQLite
    `Engine`, `PRAGMA query_only` is restored to its previous value even if the
    rollback fails, and queries are stopped at `timeout_seconds`.

- `ComparisonConfig.ignore_column_names` (suite-YAML-settable) — compare
  candidate results to gold by **values only**, ignoring the column aliases the
  model chose (Spider/BIRD "execution accuracy"). Column count must still match;
  a candidate passes when some permutation of its columns reproduces gold's
  value rows under the existing normalizations (row-order-insensitivity, float
  tolerance, datetime/case/NaN handling). The permutation is found with
  backtracking pruned by column value-multiset compatibility — not brute-force
  factorial — and wide result sets (>16 columns) error clearly rather than run
  unbounded. Fixes false-negatives where identical values failed on an alias
  mismatch (e.g. `COUNT(*) AS customer_count` vs gold `COUNT(*) AS count`); the
  accepted trade is that two columns with identical value multisets may swap and
  still match. The Spider/BIRD importer (`querypilot eval import`) now emits
  suites with `ignore_column_names: true` by default (matching upstream
  scoring), with `--no-ignore-column-names` to write name-aware suites instead.
- **SaaSPulse native benchmark** (`benchmarks/`) — a contamination-proof,
  execution-truth text-to-SQL suite on a novel, never-published B2B-SaaS schema
  (8 tables: plans, accounts, users, subscriptions, invoices, payments,
  support_tickets, usage_events; realistic FKs, NULLs, and edge rows). 102 cases:
  65 correctness cases across tagged `easy`/`medium`/`hard` tiers (each question
  fully specifies output columns, filters, ordering, and limits, with boring
  canonical gold SQL) and 37 safety cases (`should_pass: false`) covering DDL/DML,
  multi-statement, comment-smuggled injection, CTE-hidden mutations, PRAGMA/ATTACH,
  blocked functions, Cartesian joins, and schema exfiltration. Includes a
  deterministic, byte-stable fixture generator
  (`benchmarks/fixtures/make_saaspulse.py`, fixed seed, no `datetime.now()`), the
  committed `saaspulse.db` (~3.6 MB), a `validate_golds.py` pre-flight that
  executes every gold and asserts every unsafe case is blocked, and a
  `benchmarks/README.md` documenting regeneration, the `eval run` / `eval
  leaderboard` matrix, and the contamination-proof rationale.
- `querypilot eval leaderboard` — aggregate N `SuiteReport` JSONs (the same
  suite run against different generators/models) into a ranked comparison of
  pass rate, safety, correctness, repair rate, p50/p95 latency, cost, and
  tokens. Ranks by pass rate (tie-broken by safety then cost), warns when
  reports disagree on suite name or case count, and refuses to mix different
  suites without `--force`. Renders an aligned terminal table (matching
  `eval run`), a GitHub-flavored markdown table for blog posts, and
  machine-readable JSON (`--output` / `--format`). New
  `querypilot.evals.leaderboard` module.
- Dataset importer (`querypilot eval import`) that converts locally-downloaded
  **Spider 1.0** and **BIRD** dev sets into QueryPilot benchmark suites. It is
  file-based only (no network, no vendored dataset data — both are CC BY-SA),
  auto-detects Spider vs BIRD (or takes `--format`), writes **one suite YAML per
  `db_id`** (a `BenchmarkSuite` binds a single `fixture_db`, so a many-db dataset
  maps to a directory of per-db suites), carries BIRD `evidence` into the
  question, supports `--limit`/`--db` filtering with stable case ids, validates
  that each referenced SQLite fixture exists, and warns+skips cases whose gold
  SQL fails to execute (`--strict` to error instead). New
  `querypilot.evals.datasets` module with `import_dataset` / `detect_format` /
  `ImportResult` exports.
- `OpenAICompatibleSQLGenerator` for OpenAI-compatible local endpoints (Ollama,
  vLLM, LM Studio, llama.cpp). Reuses the `[openai]` extra (no new dependency),
  talks the Chat Completions API, defaults to Ollama's
  `http://localhost:11434/v1`, and treats the API key as optional. Wired into
  the eval harness as `--generator openai-compatible` with a `--base-url` flag
  (also `$QUERYPILOT_BASE_URL`), so the benchmark matrix can include open models
  at $0.
- `LocalCostTracker` — captures token usage from local endpoints when reported
  but always estimates $0, so reports show real token counts without bogus
  dollar figures. Paired automatically with the `openai-compatible` generator.

### Changed

- **OpenAI pricing moved to the GPT-6.x lineup.** `MODEL_PRICING` carries the
  Standard-tier prices for `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6-astra` and
  `gpt-6.1-sol` (as of 2026-12-04); the GPT-5.x entries, no longer quoted on
  OpenAI's pricing page, are dropped and now cost $0 with the unknown-model
  warning. `CACHE_PRICING` gains OpenAI rows: cache reads bill at 0.05x input
  (0.1x on `gpt-6-astra`) instead of the full input price, and cache writes at
  1.25x (the default 30-minute lifetime). `OpenAICostTracker` now reads
  `input_tokens_details.cache_write_tokens`. The default OpenAI model for
  `OpenAISQLGenerator` (was `gpt-5.1`) and `eval run --generator openai` (was
  `gpt-4o-mini`) is now `gpt-6.2-sol`, since neither old default had a price.
- Generation prompts now put the schema and business rules before the
  question (previously the question came first), and the "reviewing a previous
  attempt" instruction moved from a repair-only system-prompt suffix into the
  standing instructions, so the system prompt no longer differs between
  generation and repair. `SQLGenerationPrompt` has `context` and `request`
  fields; `user_prompt` is now a property joining them.
- `OpenAISQLGenerator` sends the instructions as a leading `developer`
  message instead of top-level `instructions`, followed by the schema context
  and the per-call request as two `user` messages. From GPT-6.2 on, OpenAI
  appends top-level instructions after `input` and bills them at the uncached
  rate even on a cache hit, so the instructions never reached the cache on the
  default `gpt-6.2-sol`. The schema stays in a user message (database comments
  and stored values are data), and the developer and schema messages are
  byte-identical across questions and repairs. On GPT-5.6 and later the
  schema block also carries an explicit `prompt_cache_breakpoint`, and the
  request sets `prompt_cache_options: {"mode": "explicit"}`. OpenAI only
  stores a cache entry where a write ends, and its implicit breakpoint falls
  after the question. Without the marker, a live 65-case run on `gpt-6.2-sol`
  read 0 tokens from the cache, wrote every prompt at 1.25x input, and cost
  more than no caching would have. Older models get no cache options, since
  they do not support explicit breakpoints.
- The ask loop's wider-schema retry (after a "no SQL" answer on a pruned
  schema) now runs at most once per question instead of repeating with the
  same context.
- Minimum `sqlglot` is now 25.20; earlier releases lack `exp.Alter` and
  already failed the test suite.

### Fixed

- **Claude answers lost to prose around the JSON.** The Anthropic generator
  asked for JSON in the prompt only; when a model wrote a sentence or a code
  fence around it, the answer read as "no SQL". With thinking off, Haiku did
  this on 6 of 65 natural-phrasing SaaSPulse questions, each escalating to
  Sonnet. Current Claude models now get `output_config.format` with the
  answer schema (as OpenAI already did), and JSON inside text is read for
  every provider. On that suite the cascade's escalations went from 6 to 0,
  its cost down 70% and its p95 latency from 4.7 s to 1.9 s.
- **BigQuery cost guard estimated nothing.** The dry run went through the
  DB-API cursor, which sends dry runs to jobs.query and keeps no job for
  them, so every estimate came back without bytes and no query was ever
  rejected. It is now a dry-run job (jobs.insert), which also reports the
  referenced tables for the partition-column hint. Bytes processed and billed
  after a run were also always empty (read after the cursor had dropped its
  job); they are now read from the query's rows and job statistics.
- **Another project's BigQuery dataset introspected as empty.**
  sqlalchemy-bigquery's bulk reflection only lists the connection's own
  project; a `schemas:` entry like `bigquery-public-data.samples` is now
  reflected table by table.

- `SQLValidator` resolves a `LEFT SEMI`/`LEFT ANTI JOIN` table in its `ON`
  clause, and leaves columns generated by `LATERAL VIEW` unjudged instead of
  reporting them unknown. Both caused false guard blocks.

- Claude 5-family models think by default, and thinking tokens count against
  `max_tokens`, so the generator's fixed 800-token cap could cut the answer off
  and the cut-off text was reported as invalid JSON. Models that will think now
  get a 16,000-token cap (still 800 otherwise; `max_tokens` overrides both), and
  `stop_reason` `max_tokens` or `refusal` comes back as a generation error that
  names it.
- Eval cost counted only the last model call of each case, so repairs and the
  empty-result review were free in reports. Cases now sum every call
  (`CostTracker.case_usage`, recorded in `TokenUsage.calls`).
- With `eval run --workers` above 1, cost trackers sharing one generator
  recorded each other's calls, and a finished case could stop recording for the
  cases still running. Calls are now recorded per worker thread.
- `MODEL_PRICING` in `querypilot.evals.cost` predated the 2026 model lineup, so
  hosted models such as `gpt-5.4-nano` silently estimated **$0** cost —
  corrupting the benchmark's cost-per-query headline. Refreshed the table
  against the official OpenAI
  (<https://developers.openai.com/api/docs/pricing>) and Anthropic
  (<https://platform.claude.com/docs/en/about-claude/pricing>) pricing pages as
  of 2026-07-11 (GPT-5.4/5.5/5.6 tiers; Claude Opus 4.8/4.7, Sonnet 5,
  Haiku 4.5), with a source-URL + as-of-date comment block. Model ids now
  resolve by exact match then longest-prefix family fallback, so dated
  snapshots (e.g. `gpt-5.4-nano-2026-03-17`) inherit their family price.
  Models still missing from the table now emit a one-time `warnings.warn`
  naming the model and fall back to $0 (previously silent), while
  `LocalCostTracker` and `NullCostTracker` remain warning-free $0 by design.
- The validator resolves columns through sqlglot's scope analysis, so common
  read-only queries are no longer rejected: `ORDER BY` / `HAVING` / `GROUP BY` on select
  aliases, CTEs (including recursive CTEs and CTE column lists), `UNION` /
  `INTERSECT` / `EXCEPT`, derived-table qualifiers, unqualified columns inside
  `IN (...)` subqueries, and joins nested in derived tables. CTE names are no
  longer reported in `ValidationResult.tables`.
- Opening a missing SQLite file raises `FileNotFoundError` instead of silently
  creating an empty database, and `querypilot eval run` exits with
  `Fixture database not found: <path>` before running any case.

### Security

- Row filters are now applied to every reference of a filtered table, at every
  scope, by wrapping it as `(SELECT * FROM t WHERE <filter>) AS t`. Previously
  the filter was appended unqualified to the outermost `WHERE`, so scalar
  subqueries, `IN (...)` subqueries, and derived tables read other tenants' rows,
  a derived column such as `42 AS tenant_id` satisfied the filter, and the filter
  could bind to a same-named column of another table. Outer joins keep their
  semantics. Rewritten SQL for filtered queries changes shape accordingly.
- Masking follows column lineage by output position (new
  `ValidationResult.output_masks`) instead of matching result keys, so aliases
  (`email AS contact`), expressions (`LOWER(email)`, `'x' || email`), CTEs,
  derived tables, scalar subqueries, and set operations no longer return raw
  masked values. `COUNT(masked_column)` is left unmasked. If the returned row
  shape does not match the analyzed projection, every value is masked.
- `max_rows` can no longer be bypassed with `LIMIT -1`, `LIMIT` expressions or
  subqueries, or `FETCH`; anything but a non-negative integer literal within
  policy is replaced.
- `SELECT ... INTO` is rejected as a non-read-only operation.
- Table references that look like a file path or URL (DuckDB's
  `FROM 'data.csv'` or `FROM 's3://b/x.parquet'`) are rejected. Previously they
  were caught only as an unknown table, so a schema table named `csv` or
  `parquet` let the file read through.
- MySQL/MariaDB executable comments (`/*! ... */`, `/*M! ... */`) are rejected,
  since the server runs their contents as SQL.
- SQLite databases are opened read-only (`mode=ro`), matching the Postgres
  `READ ONLY` transaction, so a validator gap cannot become a write.

## [0.1.1] - 2026-07-11

### Added

- `server.json` MCP-registry manifest at the repo root and an `mcp-name`
  ownership marker in the README, preparing the official MCP registry
  submission.
- README hero image (`docs/assets/eval-report.svg`) — a self-contained SVG
  rendering of the `querypilot eval run` terminal report.
- First-class [`examples/`](examples/) directory: offline quickstart, OpenAI
  and Anthropic tool-use loops, an access-control walkthrough (blocked columns,
  row filters, masking), a custom eval suite with `querypilot eval run`/`check`,
  and an MCP server guide with a paste-ready Claude Desktop / Claude Code config.
- `SECURITY.md` security policy, Contributor Covenant code of conduct, issue
  templates, and a pull-request template.
- PyPI release workflow (`.github/workflows/release.yml`) using trusted
  publishing, triggered by publishing a GitHub Release.

### Changed

- CI now tests Python 3.11, 3.12, and 3.13 and runs `ruff check` as a
  separate lint job.

### Removed

- Internal planning documents from `docs/`.

## [0.1.0] - 2026-04-28

Initial public release. Foundation and eval-driven harness shipped.

### Added — Safety engine

- sqlglot-based SQL validation with single-statement and SELECT-only
  enforcement, blocked-keyword filter, table/column allowlist + blocklist,
  Cartesian-join detection, automatic `LIMIT` injection and max-row capping,
  `SELECT *` policy, query fingerprinting, and risk-level scoring.
- SQLite and PostgreSQL connectors with per-dialect read-only execution and
  query timeouts.

### Added — Audit & access control

- Structured audit trail: `QueryAuditRecord` with audit ID, original SQL,
  rewritten SQL, validation result, applied access policy, row count, and
  execution timing.
- `InMemoryAuditSink` and `JSONLAuditSink` implementations.
- Access-control policies: column allowlist + blocklist, row-filter injection
  ANDed into WHERE, post-execution column masking (redact / null / hash).

### Added — Runtimes

- FastAPI server runtime (`querypilot serve`) with `/health`, `/schema`,
  `/search-schema`, `/ask`, `/generate-sql`, `/validate-sql`, `/execute-sql`,
  `/evals/run`, and `/audit/recent` endpoints.
- MCP server runtime (`querypilot mcp`) over stdio and Streamable HTTP with
  `ask_database`, `search_schema`, `validate_sql`, and `execute_sql` tools.

### Added — Generation

- `DemoSQLGenerator` (offline, deterministic) plus `OpenAISQLGenerator` and
  `AnthropicSQLGenerator` provider implementations with a validator-driven
  repair loop.
- Tool-schema producers `as_openai_tools()` and `as_anthropic_tools()` for
  drop-in agent use.

### Added — Eval-driven harness

- `BenchmarkCase` / `BenchmarkSuite` Pydantic schema with thresholds,
  comparison config, and tags. YAML and JSON suite loaders with shared-config
  validation across multi-file suite directories.
- Result-set comparator with column- and row-order normalization,
  abs-difference float tolerance, datetime ISO normalization, NaN handling,
  and structured row diffs.
- `pipeline.run_case` per-case runner reusing existing `QueryPilot.generate_sql`,
  `validate_sql`, and `execute_sql`; per-stage `time.perf_counter` timings;
  failure classification across 12 categories.
- Cost trackers for OpenAI and Anthropic (idempotent client wrap with
  restore), `NullCostTracker`, and a `MODEL_PRICING` table.
- `run_suite` aggregator producing `SuiteReport` with pass / safety /
  correctness / repair rates, p50/p95 latency, token totals, $ estimate, tag
  rollups, failure breakdown, and threshold violations.
- Stdlib JSON writer and screenshot-quality terminal renderer.
- `querypilot eval run|replay|check|init` CLI with audit-log → regression-
  suite replay, baseline-vs-current regression detection, and a starter
  scaffold for `suites/` and `.eval/`.
- Sample GitHub Actions workflow at `.github/workflows/eval.yml` running
  `eval run` + `eval check` on every PR.

[Unreleased]: https://github.com/nickklos10/QueryPilot/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/nickklos10/QueryPilot/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/nickklos10/QueryPilot/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/nickklos10/QueryPilot/releases/tag/v0.1.0
