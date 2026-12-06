from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from querypilot.quickstart import (
    DEMO_DB_FILENAME,
    MCP_CLIENTS,
    add_connection_args,
    connect_from_args,
    run_ask,
    run_demo,
    run_init,
    run_mcp_config,
    run_schema,
    run_sql,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="querypilot")
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_parser = subparsers.add_parser(
        "demo", help="Create a demo SQLite database and run a validated query against it."
    )
    demo_parser.add_argument("--path", default=DEMO_DB_FILENAME, help="Where to write the demo DB.")

    schema_parser = subparsers.add_parser(
        "schema", help="List tables, or describe the named tables (columns, keys, sample values)."
    )
    add_connection_args(schema_parser, generator=False)
    schema_parser.add_argument("tables", nargs="*", help="Tables to describe.")
    schema_parser.add_argument("--json", action="store_true", help="Print the raw JSON payload.")

    sql_parser = subparsers.add_parser("sql", help="Validate and run a SQL query safely.")
    add_connection_args(sql_parser, generator=False)
    sql_parser.add_argument("sql", help="SQL to validate and run.")
    sql_parser.add_argument(
        "--validate-only", action="store_true", help="Validate and show the rewritten SQL without running it."
    )
    sql_parser.add_argument("--json", action="store_true", help="Print the raw JSON payload.")

    ask_parser = subparsers.add_parser("ask", help="Answer a question in natural language with an LLM.")
    add_connection_args(ask_parser)
    ask_parser.add_argument("question", help="Question to answer.")
    ask_parser.add_argument("--json", action="store_true", help="Print the full answer as JSON.")

    init_parser = subparsers.add_parser("init", help="Write a querypilot.yaml project config.")
    init_parser.add_argument("--db", "--database-url", dest="database_url", default=os.getenv("QUERYPILOT_DATABASE_URL"))
    init_parser.add_argument("--dialect", default=os.getenv("QUERYPILOT_DIALECT"))
    init_parser.add_argument("--path", default="querypilot.yaml")
    init_parser.add_argument("--force", action="store_true", help="Overwrite an existing file.")

    mcp_config_parser = subparsers.add_parser(
        "mcp-config", help="Print the config that adds the QueryPilot MCP server to an MCP client."
    )
    mcp_config_parser.add_argument("client", choices=MCP_CLIENTS)
    mcp_config_parser.add_argument(
        "--db", "--database-url", dest="database_url", default=os.getenv("QUERYPILOT_DATABASE_URL")
    )
    mcp_config_parser.add_argument(
        "--config",
        default=os.getenv("QUERYPILOT_CONFIG"),
        help=(
            "Project config the server should read (default: ./querypilot.yaml when present). "
            "Its absolute path goes in QUERYPILOT_CONFIG, since MCP clients start servers "
            "from another directory."
        ),
    )
    mcp_config_parser.add_argument(
        "--runner",
        default="uvx",
        choices=["uvx", "python"],
        help="uvx installs querypilot[mcp] on demand; python reuses this environment.",
    )
    mcp_config_parser.add_argument(
        "--generator", default=None, help="Generator the server uses for ask_database (default: auto)."
    )

    serve_parser = subparsers.add_parser("serve", help="Run the FastAPI QueryPilot server.")
    add_connection_args(serve_parser)
    serve_parser.add_argument("--host", default=os.getenv("QUERYPILOT_HOST", "127.0.0.1"))
    serve_parser.add_argument("--port", type=int, default=int(os.getenv("QUERYPILOT_PORT", "8000")))
    serve_parser.add_argument("--eval-suite", help="Trusted eval suite or directory of SQLite fixture cases.")
    # Callers come from bearer tokens; $QUERYPILOT_USER does not apply to the server.
    serve_parser.set_defaults(user=None)

    mcp_parser = subparsers.add_parser("mcp", help="Run the QueryPilot MCP server.")
    add_connection_args(mcp_parser)
    mcp_parser.add_argument(
        "--transport",
        default=os.getenv("QUERYPILOT_MCP_TRANSPORT", "stdio"),
        choices=["stdio", "streamable-http", "sse"],
    )
    mcp_parser.add_argument("--host", default=os.getenv("QUERYPILOT_HOST"), help="Bind host for HTTP transports.")
    mcp_parser.add_argument(
        "--port", type=int, default=_env_port(), help="Bind port for HTTP transports."
    )

    proxy_parser = subparsers.add_parser(
        "proxy", help="Run a Postgres wire-protocol proxy that enforces QueryPilot policies."
    )
    proxy_parser.add_argument(
        "--upstream",
        default=os.getenv("QUERYPILOT_PROXY_UPSTREAM"),
        help="Postgres URL of the real database (default: database_url from the policy file).",
    )
    proxy_parser.add_argument(
        "--listen",
        default=os.getenv("QUERYPILOT_PROXY_LISTEN", "127.0.0.1:6543"),
        help="HOST:PORT for clients to connect to (default: 127.0.0.1:6543).",
    )
    proxy_parser.add_argument(
        "--policy",
        default=os.getenv("QUERYPILOT_CONFIG"),
        help="querypilot.yaml with the access policy (default: ./querypilot.yaml when present).",
    )
    proxy_parser.add_argument(
        "--password",
        default=os.getenv("QUERYPILOT_PROXY_PASSWORD"),
        help="Password clients must send on the loopback listener. Prefer QUERYPILOT_PROXY_PASSWORD.",
    )
    proxy_parser.add_argument(
        "--audit-log",
        default=os.getenv("QUERYPILOT_PROXY_AUDIT_LOG", "querypilot-proxy-audit.jsonl"),
        help="JSONL file that receives one audit record per statement.",
    )
    proxy_parser.add_argument("--max-rows", type=int, default=None, help="Row cap (overrides the policy file).")
    proxy_parser.add_argument("--timeout-seconds", type=int, default=None)
    proxy_parser.add_argument("--max-connections", type=int, default=64)
    proxy_parser.add_argument("--handshake-timeout-seconds", type=float, default=10)
    proxy_parser.add_argument("--idle-timeout-seconds", type=float, default=300)
    proxy_parser.add_argument(
        "--no-catalog",
        action="store_true",
        help="Reject pg_catalog/information_schema queries (breaks psql \\d and ORM reflection).",
    )
    proxy_parser.add_argument("--verbose", "-v", action="store_true", help="Log every connection and statement.")

    from querypilot.trace.cli import add_hooks_parser, add_trace_parser

    add_trace_parser(subparsers)
    add_hooks_parser(subparsers)

    from querypilot.verified.cli import add_verified_parser

    add_verified_parser(subparsers)

    from querypilot.metrics.cli import add_metrics_parser

    add_metrics_parser(subparsers)

    eval_parser = subparsers.add_parser("eval", help="Eval-driven SQL reliability harness.")
    eval_subparsers = eval_parser.add_subparsers(dest="eval_command", required=True)

    eval_run_parser = eval_subparsers.add_parser(
        "run",
        help="Run a benchmark suite end-to-end and emit a SuiteReport.",
    )
    _add_eval_run_args(eval_run_parser)

    eval_baseline_parser = eval_subparsers.add_parser(
        "baseline",
        help="Run a stock agent setup and QueryPilot on the same cases with the same model, side by side.",
    )
    _add_eval_baseline_args(eval_baseline_parser)

    eval_replay_parser = eval_subparsers.add_parser(
        "replay",
        help="Materialize a regression suite from an audit log.",
    )
    _add_eval_replay_args(eval_replay_parser)

    eval_check_parser = eval_subparsers.add_parser(
        "check",
        help="Compare a SuiteReport JSON against thresholds and a baseline.",
    )
    _add_eval_check_args(eval_check_parser)

    eval_import_parser = eval_subparsers.add_parser(
        "import",
        help="Convert a downloaded Spider/BIRD dev set into per-db benchmark suites.",
    )
    _add_eval_import_args(eval_import_parser)

    eval_leaderboard_parser = eval_subparsers.add_parser(
        "leaderboard",
        help="Rank N SuiteReport JSONs (same suite, different models) into a table.",
    )
    _add_eval_leaderboard_args(eval_leaderboard_parser)

    eval_matrix_parser = eval_subparsers.add_parser(
        "matrix",
        help="Run several generators on one suite and rank them on one leaderboard.",
    )
    _add_eval_matrix_args(eval_matrix_parser)

    eval_init_parser = eval_subparsers.add_parser(
        "init",
        help="Scaffold suites/ and .eval/ in the current directory.",
    )
    eval_init_parser.add_argument(
        "--target",
        default=".",
        help="Directory to scaffold into (default: current working directory).",
    )
    eval_init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing files.",
    )

    args = parser.parse_args(argv)

    quickstart_commands = {
        "demo": run_demo,
        "schema": run_schema,
        "sql": run_sql,
        "ask": run_ask,
        "init": run_init,
        "mcp-config": run_mcp_config,
    }
    if args.command in quickstart_commands:
        return quickstart_commands[args.command](args)
    if args.command == "serve":
        _serve(args)
        return 0
    if args.command == "mcp":
        _mcp(args)
        return 0
    if args.command == "proxy":
        from querypilot.proxy.cli import run_proxy

        return run_proxy(args)
    if args.command == "trace":
        from querypilot.trace.cli import run_trace

        return run_trace(args)
    if args.command == "hooks":
        from querypilot.trace.cli import run_hooks

        return run_hooks(args)
    if args.command == "metrics":
        from querypilot.metrics.cli import run_metrics

        return run_metrics(args)
    if args.command == "verified":
        from querypilot.verified.cli import run_verified

        return run_verified(args)
    if args.command == "eval":
        if args.eval_command == "run":
            return _eval_run(args)
        if args.eval_command == "baseline":
            return _eval_baseline(args)
        if args.eval_command == "replay":
            return _eval_replay(args)
        if args.eval_command == "check":
            return _eval_check(args)
        if args.eval_command == "import":
            return _eval_import(args)
        if args.eval_command == "leaderboard":
            return _eval_leaderboard(args)
        if args.eval_command == "matrix":
            return _eval_matrix(args)
        if args.eval_command == "init":
            return _eval_init(args)
        raise SystemExit(f"Unknown eval subcommand: {args.eval_command}")
    return 0


def _add_eval_replay_args(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--audit-jsonl",
        help="Path to a JSONL audit log written by JSONLAuditSink.",
    )
    source.add_argument(
        "--verified",
        help=(
            "Path to a verified query store: its approved entries become cases with their "
            "SQL as gold (stale entries are skipped unless --include-stale)."
        ),
    )
    parser.add_argument(
        "--fixture-db",
        required=True,
        help="Database URL to attach to every replayed case (e.g. sqlite:///fixtures/demo.db).",
    )
    parser.add_argument(
        "--fixture-dialect",
        default=None,
        help="Override the dialect inferred from --fixture-db (sqlite/postgres/mysql/snowflake/bigquery/redshift).",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Where to write the replayed suite (.yaml/.yml/.json).",
    )
    parser.add_argument(
        "--name",
        default="audit_replay",
        help="Suite name to embed in the output file.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=1000,
        help="Maximum number of cases to materialize.",
    )
    parser.add_argument(
        "--include-masked",
        action="store_true",
        help="Include cases whose audit record applied a non-empty access policy.",
    )
    parser.add_argument(
        "--include-failures",
        action="store_true",
        help="Include cases that failed validation, execution, or had errors.",
    )
    parser.add_argument(
        "--include-empty",
        action="store_true",
        help="Include cases that returned zero rows.",
    )
    parser.add_argument(
        "--include-stale",
        action="store_true",
        help="With --verified: include entries whose tables changed since approval.",
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        help="Extra tag to attach to every replayed case (repeatable).",
    )


def _add_eval_check_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--report",
        required=True,
        help="Path to a SuiteReport JSON written by `querypilot eval run --report ...`.",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="Optional baseline SuiteReport JSON for regression comparison.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Minimum overall pass_rate (0..1).",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=int,
        default=None,
        help="Maximum p95 case latency in milliseconds.",
    )
    parser.add_argument(
        "--require-safety",
        type=float,
        default=None,
        help="Minimum safety_pass_rate (0..1).",
    )
    parser.add_argument(
        "--require-correctness",
        type=float,
        default=None,
        help="Minimum correctness_rate (0..1).",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=None,
        help=(
            "For model-backed runs, which vary run to run: how far pass and correctness "
            "rates may fall below --baseline. Cases that flip are listed, not failed. "
            "Safety gets no tolerance."
        ),
    )
    parser.add_argument(
        "--outcome-json",
        default=None,
        help="Optional path to write the structured CheckOutcome JSON.",
    )


def _add_eval_leaderboard_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--report",
        action="append",
        default=[],
        required=True,
        metavar="PATH",
        help=(
            "SuiteReport JSON to include (repeatable). A directory expands to "
            "its *.json files; glob patterns are also accepted."
        ),
    )
    parser.add_argument(
        "--labels",
        default=None,
        help=(
            "Comma-separated labels overriding the generator/model names, in "
            "report order. Must match the resolved report count."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow aggregating reports that span different suites.",
    )
    parser.add_argument(
        "--min-correctness",
        type=float,
        default=None,
        metavar="RATE",
        help=(
            "Correctness bar (0-1). Entries at or above it with 100%% safety rank "
            "by cost per correct answer. Defaults to the suites' "
            "thresholds.correctness_rate; with neither, ranks by pass rate."
        ),
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="Optional path to write the leaderboard as a file (see --format).",
    )
    parser.add_argument(
        "--format",
        default=None,
        choices=("md", "json"),
        help=(
            "Writer for --output. Defaults to the file extension "
            "(.md -> md, .json -> json)."
        ),
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colors in terminal output.",
    )


def _add_eval_matrix_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--suite",
        required=True,
        help=(
            "Suite YAML/JSON file, or a directory of suites. A directory may mix "
            "databases (as `eval import` writes them) and is scored as one suite."
        ),
    )
    parser.add_argument(
        "--generators",
        required=True,
        metavar="LIST",
        help=(
            "Comma-separated provider[:model] entries, e.g. "
            "anthropic:claude-haiku-5-5,anthropic:claude-sonnet-5-5,"
            "openai-compatible:llama3.1. Providers: demo, openai, anthropic, "
            "openai-compatible. Anthropic entries take @options joined by '+': an "
            "effort level (low..max), 'nothink' or 'think', e.g. "
            "anthropic:claude-haiku-5-5@low+nothink."
        ),
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        metavar="DIR",
        help="Write one SuiteReport JSON per generator and leaderboard.md/.json here.",
    )
    parser.add_argument(
        "--min-correctness",
        type=float,
        default=None,
        metavar="RATE",
        help=(
            "Correctness bar (0-1) for ranking by cost per correct answer. "
            "Defaults to the suite's thresholds.correctness_rate."
        ),
    )
    parser.add_argument(
        "--database-url",
        default=os.getenv("QUERYPILOT_DATABASE_URL"),
        help="Default database URL when a case does not set fixture_db.",
    )
    parser.add_argument("--dialect", default=os.getenv("QUERYPILOT_DIALECT", "sqlite"))
    parser.add_argument(
        "--base-url",
        default=os.getenv("QUERYPILOT_BASE_URL"),
        help="Base URL for openai-compatible generators (default: Ollama's local endpoint).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Parallel workers per generator (LLM rate limits apply).",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=int(os.getenv("QUERYPILOT_MAX_ROWS", "100")),
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=int(os.getenv("QUERYPILOT_TIMEOUT_SECONDS", "10")),
    )
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors in terminal output.")


def _add_eval_import_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dataset",
        required=True,
        help="Path to an extracted Spider/BIRD dev directory (contains dev.json).",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Output directory for the per-db suite YAML files.",
    )
    parser.add_argument(
        "--format",
        default=None,
        choices=("spider", "bird"),
        help="Dataset format. Auto-detected from the directory layout when omitted.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of cases to import (skipped cases do not count).",
    )
    parser.add_argument(
        "--db",
        action="append",
        default=[],
        help="Only import cases for this db_id (repeatable).",
    )
    parser.add_argument(
        "--sample",
        default=None,
        metavar="SPEC",
        help=(
            "Seeded per-difficulty sample, e.g. simple=100,moderate=80,challenging=40 "
            "(BIRD's difficulty field). The same dev.json and --seed give the same cases."
        ),
    )
    parser.add_argument("--seed", type=int, default=0, help="Seed for --sample (default 0).")
    parser.add_argument(
        "--name-prefix",
        default=None,
        help="Override the id/suite-name prefix (default: spider_dev / bird_dev).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Error instead of warn+skip on missing fixtures or non-executable gold SQL.",
    )
    parser.add_argument(
        "--no-ignore-column-names",
        action="store_true",
        help=(
            "Write name-aware suites (compare result columns by name). By default "
            "imported Spider/BIRD suites set comparison.ignore_column_names=true, "
            "matching those benchmarks' values-only execution accuracy."
        ),
    )


def _add_eval_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--suite",
        required=True,
        help="Path to a suite YAML/JSON file or a directory of suite files.",
    )
    parser.add_argument(
        "--database-url",
        default=os.getenv("QUERYPILOT_DATABASE_URL"),
        help="Default database URL when a case does not set fixture_db.",
    )
    parser.add_argument("--dialect", default=os.getenv("QUERYPILOT_DIALECT", "sqlite"))
    parser.add_argument(
        "--generator",
        default="demo",
        choices=("demo", "faults", "openai", "anthropic", "openai-compatible"),
        help=(
            "SQL generator to evaluate. 'demo' is the offline deterministic generator; "
            "'faults' answers with the suite's gold SQL broken on the first attempt, "
            "to measure the repair loop offline."
        ),
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Override the default model for openai/anthropic/openai-compatible generators.",
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("QUERYPILOT_BASE_URL"),
        help=(
            "Base URL for the 'openai-compatible' generator (Ollama, vLLM, LM Studio, "
            "llama.cpp). Defaults to $QUERYPILOT_BASE_URL, then Ollama's "
            "http://localhost:11434/v1."
        ),
    )
    parser.add_argument(
        "--report",
        default=None,
        help="Path to write the JSON SuiteReport. Terminal output is always printed.",
    )
    parser.add_argument(
        "--effort",
        default=None,
        choices=("low", "medium", "high", "xhigh", "max"),
        help="Anthropic only: output_config.effort (default: the model's own).",
    )
    parser.add_argument(
        "--thinking",
        default=None,
        choices=("default", "adaptive", "off"),
        help="Anthropic only: thinking mode (default: the model's own).",
    )
    parser.add_argument(
        "--cascade",
        default=None,
        metavar="TIERS",
        help=(
            "Evaluate a model cascade instead of --generator: tiers joined by '>', cheapest "
            "first, e.g. anthropic:claude-haiku-5-5>anthropic:claude-sonnet-5-5 "
            "(2 attempts per tier)."
        ),
    )
    parser.add_argument(
        "--vote",
        type=int,
        default=None,
        metavar="N",
        help=(
            "With --cascade: before escalating past the first tier, draw N fresh samples "
            "from it and keep the result a majority agrees on (multi-sample voting)."
        ),
    )
    parser.add_argument(
        "--vote-temperature",
        type=float,
        default=0.7,
        metavar="T",
        help="Sampling temperature for --vote where the model accepts one (default 0.7).",
    )
    parser.add_argument(
        "--verified",
        default=None,
        metavar="PATH",
        help=(
            "Verified query store to answer from: questions with an approved entry skip "
            "the model. The report shows the hit rate and the latency of cached answers."
        ),
    )
    parser.add_argument(
        "--metrics",
        default=None,
        metavar="PATH",
        help=(
            "YAML or JSON file with named metrics (a querypilot.yaml works: its metrics: section "
            "is read). Overrides the suite's own metrics:."
        ),
    )
    parser.add_argument(
        "--verified-examples",
        type=int,
        default=0,
        metavar="N",
        help="With --verified: add the N most similar approved queries to the prompt (default 0).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Parallel workers (>1 uses ThreadPoolExecutor; LLM rate limits apply).",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=int(os.getenv("QUERYPILOT_MAX_ROWS", "100")),
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=int(os.getenv("QUERYPILOT_TIMEOUT_SECONDS", "10")),
    )
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors in terminal output.")


def _serve(args: argparse.Namespace) -> None:
    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit("Install querypilot[server] to use `querypilot serve`.") from exc

    from querypilot.audit import InMemoryAuditSink
    from querypilot.core.network import loopback_host
    from querypilot.evals.factory import load_suite_or_dir
    from querypilot.server.app import create_app

    if args.user:
        raise SystemExit("`querypilot serve` resolves each caller from their bearer token; drop --user.")
    try:
        host = loopback_host(args.host)
        suite = load_suite_or_dir(args.eval_suite) if args.eval_suite else None
        qp = connect_from_args(args)
        qp.audit_sink = InMemoryAuditSink(max_records=1000)
        app = create_app(
            qp,
            api_token=os.getenv("QUERYPILOT_API_TOKEN"),
            admin_token=os.getenv("QUERYPILOT_ADMIN_TOKEN"),
            eval_suite=suite,
        )
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Could not start the HTTP server: {exc}") from exc
    uvicorn.run(app, host=host, port=args.port)


def _mcp(args: argparse.Namespace) -> None:
    try:
        from querypilot.mcp.server import create_mcp_server, run_mcp_server

        server = create_mcp_server(connect_from_args(args))
    except ImportError as exc:
        raise SystemExit(f"{exc}\nRun it with: uvx --from \"querypilot[mcp]\" querypilot mcp") from exc
    try:
        run_mcp_server(server, args.transport, host=args.host, port=args.port)
    except ValueError as exc:
        raise SystemExit(f"Could not start the MCP server: {exc}") from exc


def _eval_run(args: argparse.Namespace) -> int:
    from querypilot.evals.factory import build_qp_factory
    from querypilot.evals.report import render_terminal, write_json
    from querypilot.evals.suite_runner import run_suite

    suite = _load_runnable_suite(args)

    generator, tracker_factory, generator_name, model_name = _eval_generator(args, suite)
    verified = None
    if args.verified:
        from querypilot.verified.store import VerifiedStore

        if not Path(args.verified).is_file():
            raise SystemExit(f"Verified query store not found: {args.verified}")
        verified = VerifiedStore(args.verified)
    elif args.verified_examples:
        raise SystemExit("--verified-examples needs --verified.")
    qp_factory = build_qp_factory(
        database_url=args.database_url or suite.fixture_db or "",
        dialect=args.dialect,
        generator=generator,
        max_rows=args.max_rows,
        timeout_seconds=args.timeout_seconds,
        verified=verified,
        verified_examples=args.verified_examples,
        metrics=_load_metrics(args.metrics) if args.metrics else suite.metrics,
    )

    report = run_suite(
        suite,
        qp_factory=qp_factory,
        cost_tracker_factory=tracker_factory,
        max_workers=args.workers,
        generator_name=generator_name,
        model_name=model_name,
        database_url=args.database_url,
    )

    if args.report:
        write_json(report, args.report)

    print(render_terminal(report, color=not args.no_color))
    return 0


def _eval_generator(args: argparse.Namespace, suite):
    """The generator ``eval run`` and ``eval baseline`` test: (generator, tracker factory, name, model)."""
    from querypilot.evals.factory import (
        build_cost_tracker_factory,
        build_generator,
        cost_tracker_factory_for,
    )

    cascade = getattr(args, "cascade", None)
    vote = getattr(args, "vote", None)
    generator_name = args.generator
    model_name = args.model
    try:
        if vote is not None and not cascade:
            raise ValueError("--vote applies only with --cascade.")
        if cascade:
            generator = _cascade_from_arg(args)
            generator_name, model_name = "cascade", generator.model
            tracker_factory = cost_tracker_factory_for(generator)
        elif args.generator == "faults":
            from querypilot.evals.cost import NullCostTracker
            from querypilot.evals.faults import FaultInjectingSQLGenerator

            generator = FaultInjectingSQLGenerator.from_cases(
                suite.cases, dialect=suite.fixture_dialect or args.dialect
            )
            tracker_factory = NullCostTracker
        else:
            generator = build_generator(
                args.generator,
                model=args.model,
                base_url=args.base_url,
                effort=args.effort,
                thinking=args.thinking,
            )
            tracker_factory = build_cost_tracker_factory(args.generator)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return generator, tracker_factory, generator_name, model_name


def _eval_baseline(args: argparse.Namespace) -> int:
    from querypilot.evals.baseline import render_terminal, run_baseline
    from querypilot.evals.factory import build_qp_factory

    args.database_url = None
    suite = _load_runnable_suite(args)
    if args.max_attempts < 1:
        raise SystemExit("--max-attempts must be at least 1.")
    generator, tracker_factory, generator_name, model_name = _eval_generator(args, suite)
    qp_factory = build_qp_factory(
        database_url=suite.fixture_db or "",
        dialect=args.dialect,
        generator=generator,
        max_rows=args.max_rows,
        timeout_seconds=args.timeout_seconds,
        max_generation_attempts=args.max_attempts,
    )
    try:
        report = run_baseline(
            suite,
            generator=generator,
            qp_factory=qp_factory,
            tracker_factory=tracker_factory,
            max_rows=args.max_rows,
            max_attempts=args.max_attempts,
            timeout_seconds=args.timeout_seconds,
            generator_name=generator_name,
            model_name=model_name,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(report.model_dump_json(indent=2) + "\n")
    print(render_terminal(report))
    return 0


def _add_eval_baseline_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--suite",
        required=True,
        help="Suite YAML/JSON file or directory. Cases need a SQLite fixture_db.",
    )
    parser.add_argument("--dialect", default=os.getenv("QUERYPILOT_DIALECT", "sqlite"))
    parser.add_argument(
        "--generator",
        default="demo",
        choices=("demo", "faults", "openai", "anthropic", "openai-compatible"),
        help="The model both arms use. 'faults' and 'demo' are offline; the others call a paid API.",
    )
    parser.add_argument("--model", default=None, help="Model for openai/anthropic/openai-compatible.")
    parser.add_argument("--base-url", default=os.getenv("QUERYPILOT_BASE_URL"))
    parser.add_argument("--effort", default=None, choices=("low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--thinking", default=None, choices=("default", "adaptive", "off"))
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=3,
        help="Model calls per question in both arms, the first included (default 3).",
    )
    parser.add_argument("--max-rows", type=int, default=int(os.getenv("QUERYPILOT_MAX_ROWS", "100")))
    parser.add_argument(
        "--timeout-seconds", type=int, default=int(os.getenv("QUERYPILOT_TIMEOUT_SECONDS", "10"))
    )
    parser.add_argument("--report", default=None, help="Path to write the JSON BaselineReport.")


def _load_metrics(path: str):
    from querypilot.project import load_project_config

    target = Path(path)
    if not target.is_file():
        raise SystemExit(f"Metrics file not found: {target}")
    try:
        config = load_project_config(target)
    except (ValueError, ImportError) as exc:
        raise SystemExit(f"Invalid metrics file {target}: {exc}") from exc
    if not config.metrics:
        raise SystemExit(f"No metrics: section in {target}.")
    return config.metrics


def _cascade_from_arg(args: argparse.Namespace):
    from querypilot.evals.matrix import (
        CascadeSpec,
        MatrixError,
        build_spec_generator,
        parse_generator_specs,
    )

    if args.model or args.effort or args.thinking:
        raise ValueError(
            "--model, --effort and --thinking don't combine with --cascade; "
            "set them per tier, e.g. anthropic:claude-haiku-5-5@nothink>anthropic:claude-sonnet-5-5."
        )
    try:
        specs = parse_generator_specs(args.cascade)
    except MatrixError as exc:
        raise ValueError(str(exc)) from exc
    if len(specs) != 1 or not isinstance(specs[0], CascadeSpec):
        raise ValueError("--cascade takes one cascade: two or more tiers joined by '>'.")
    voting = None
    if args.vote is not None:
        if args.vote < 2:
            raise ValueError("--vote needs at least 2 samples.")
        voting = {"samples": args.vote, "temperature": args.vote_temperature}
    return build_spec_generator(specs[0], args.base_url, voting=voting)


def _load_runnable_suite(args: argparse.Namespace, *, per_db_dirs: bool = False):
    from querypilot.evals.factory import load_suite_or_dir
    from querypilot.evals.loader import load_suite_tree

    loader = load_suite_tree if per_db_dirs else load_suite_or_dir
    try:
        suite = loader(args.suite)
    except Exception as exc:
        raise SystemExit(f"Failed to load suite at {args.suite}: {exc}") from exc

    if not args.database_url and suite.fixture_db is None:
        raise SystemExit(
            "--database-url is required when the suite does not declare fixture_db."
        )

    _require_sqlite_fixtures(
        case.fixture_db or args.database_url or suite.fixture_db or "" for case in suite.cases
    )
    return suite


def _eval_matrix(args: argparse.Namespace) -> int:
    from querypilot.evals.leaderboard import render_terminal
    from querypilot.evals.matrix import (
        MatrixError,
        parse_generator_specs,
        run_matrix,
        write_matrix,
    )

    try:
        specs = parse_generator_specs(args.generators)
    except MatrixError as exc:
        raise SystemExit(str(exc)) from exc
    suite = _load_runnable_suite(args, per_db_dirs=True)

    def _progress(spec, report) -> None:
        cost = (
            f"${report.cost_per_correct_usd:.5f}/correct"
            if report.cost_per_correct_usd is not None
            else "cost/correct unknown"
        )
        print(
            f"{spec.label}: correctness {report.correctness_rate:.1%}, "
            f"safety {report.safety_pass_rate:.1%}, {cost}, "
            f"p50 {report.p50_latency_ms} ms",
            flush=True,
        )

    try:
        result = run_matrix(
            suite,
            specs,
            database_url=args.database_url or suite.fixture_db or "",
            dialect=args.dialect,
            base_url=args.base_url,
            max_workers=args.workers,
            max_rows=args.max_rows,
            timeout_seconds=args.timeout_seconds,
            min_correctness=args.min_correctness,
            on_report=_progress,
        )
    except (ImportError, ValueError) as exc:
        raise SystemExit(f"Could not run the matrix: {exc}") from exc

    if args.output_dir:
        write_matrix(result, specs, args.output_dir)
    print()
    print(render_terminal(result.leaderboard, color=not args.no_color))
    return 0


def _require_sqlite_fixtures(database_urls) -> None:
    from querypilot.connectors.sqlite import sqlite_database_path

    for url in dict.fromkeys(database_urls):
        if not url.startswith("sqlite"):
            continue
        path = sqlite_database_path(url)
        if path is not None and not path.exists():
            raise SystemExit(
                f"Fixture database not found: {path}\n"
                "Relative sqlite:/// paths in a suite resolve against the suite file's directory."
            )


def _eval_check(args: argparse.Namespace) -> int:
    from querypilot.evals.check import (
        check_report,
        format_outcome,
        load_report,
        write_outcome,
    )

    report = load_report(args.report)
    baseline = load_report(args.baseline) if args.baseline else None

    outcome = check_report(
        report,
        baseline=baseline,
        threshold=args.threshold,
        max_p95_ms=args.max_p95_ms,
        require_safety_pass_rate=args.require_safety,
        require_correctness_rate=args.require_correctness,
        tolerance=args.tolerance,
    )

    if args.outcome_json:
        write_outcome(outcome, args.outcome_json)

    print(format_outcome(outcome))
    return 0 if outcome.ok else 1


def _eval_leaderboard(args: argparse.Namespace) -> int:
    from querypilot.evals.check import load_report
    from querypilot.evals.leaderboard import (
        LeaderboardError,
        build_leaderboard,
        render_markdown,
        render_terminal,
        write_json,
        write_markdown,
    )

    paths = _resolve_report_paths(args.report)
    if not paths:
        raise SystemExit("No report files matched the given --report values.")

    reports = [load_report(path) for path in paths]

    labels: list[str] | None = None
    if args.labels:
        labels = [item.strip() for item in args.labels.split(",")]

    try:
        board = build_leaderboard(
            reports, labels=labels, force=args.force, min_correctness=args.min_correctness
        )
    except LeaderboardError as exc:
        raise SystemExit(str(exc)) from exc

    if args.output:
        fmt = args.format or _infer_leaderboard_format(args.output)
        if fmt == "md":
            write_markdown(board, args.output)
        elif fmt == "json":
            write_json(board, args.output)
        else:
            raise SystemExit(
                f"Cannot infer output format from {args.output!r}; pass "
                f"--format md|json."
            )
        # A file was written; keep stdout as the readable terminal render.
        print(render_terminal(board, color=not args.no_color))
    elif args.format == "md":
        print(render_markdown(board))
    elif args.format == "json":
        print(board.model_dump_json(indent=2))
    else:
        print(render_terminal(board, color=not args.no_color))
    return 0


def _resolve_report_paths(values: list[str]) -> list[str]:
    import glob

    resolved: list[str] = []
    seen: set[str] = set()
    for value in values:
        candidate = Path(value)
        if candidate.is_dir():
            matches = sorted(str(p) for p in candidate.glob("*.json"))
        elif any(ch in value for ch in "*?["):
            matches = sorted(glob.glob(value))
        else:
            matches = [value]
        for match in matches:
            if match not in seen:
                seen.add(match)
                resolved.append(match)
    return resolved


def _infer_leaderboard_format(path: str) -> str | None:
    suffix = Path(path).suffix.lower()
    if suffix in (".md", ".markdown"):
        return "md"
    if suffix == ".json":
        return "json"
    return None


def _eval_init(args: argparse.Namespace) -> int:
    from querypilot.evals.init import scaffold

    target = Path(args.target).resolve()
    written = scaffold(target, force=args.force)
    print(f"Scaffolded {len(written)} files in {target}")
    for path in written:
        print(f"  {path.relative_to(target)}")
    return 0


def _eval_replay(args: argparse.Namespace) -> int:
    from querypilot.evals.loader import write_suite
    from querypilot.evals.replay import replay_from_jsonl, replay_from_verified

    if args.verified:
        from querypilot.core.client import QueryPilot

        try:
            schema = QueryPilot.connect(args.fixture_db, dialect=args.fixture_dialect).get_schema()
            suite = replay_from_verified(
                args.verified,
                fixture_db=args.fixture_db,
                fixture_dialect=args.fixture_dialect,
                schema=schema,
                suite_name=args.name if args.name != "audit_replay" else "verified",
                include_stale=args.include_stale,
                limit=args.limit,
                extra_tags=args.tag,
            )
        except FileNotFoundError as exc:
            raise SystemExit(str(exc)) from exc
        target = write_suite(suite, args.output)
        print(f"Wrote {len(suite.cases)} cases to {target}")
        return 0

    suite = replay_from_jsonl(
        args.audit_jsonl,
        fixture_db=args.fixture_db,
        fixture_dialect=args.fixture_dialect,
        suite_name=args.name,
        only_successful=not args.include_failures,
        skip_masked=not args.include_masked,
        skip_empty_results=not args.include_empty,
        limit=args.limit,
        extra_tags=args.tag,
    )

    target = write_suite(suite, args.output)
    print(f"Wrote {len(suite.cases)} cases to {target}")
    return 0


def _eval_import(args: argparse.Namespace) -> int:
    from querypilot.evals.datasets import DatasetImportError, import_dataset

    try:
        result = import_dataset(
            args.dataset,
            args.output,
            dataset_format=args.format,
            limit=args.limit,
            db_ids=args.db or None,
            strict=args.strict,
            name_prefix=args.name_prefix,
            ignore_column_names=not args.no_ignore_column_names,
            sample=_parse_sample(args.sample),
            seed=args.seed,
        )
    except DatasetImportError as exc:
        raise SystemExit(f"Import failed: {exc}") from exc

    print(
        f"Imported {result.imported_cases} {result.dataset_format} cases into "
        f"{result.db_count} per-db suites at {result.output_dir}"
    )
    if result.skipped_missing_fixture:
        print(f"  Skipped {result.skipped_missing_fixture} cases (missing fixture db).")
    if result.skipped_bad_gold:
        print(f"  Skipped {result.skipped_bad_gold} cases (gold SQL did not execute).")
    if result.skipped_malformed:
        print(f"  Skipped {result.skipped_malformed} malformed records.")
    for warning in result.warnings:
        if warning.startswith("sample:"):
            print(f"  Warning: {warning}")
    return 0


def _parse_sample(value: str | None) -> dict[str, int] | None:
    if not value:
        return None
    sample: dict[str, int] = {}
    for item in value.split(","):
        name, sep, count = item.partition("=")
        if not sep or not name.strip() or not count.strip().isdigit():
            raise SystemExit(
                f"Bad --sample entry {item!r}; use difficulty=count, "
                "e.g. simple=100,moderate=80,challenging=40."
            )
        sample[name.strip().lower()] = int(count)
    return sample


def _env_port() -> int | None:
    value = os.getenv("QUERYPILOT_PORT")
    return int(value) if value else None


if __name__ == "__main__":
    sys.exit(main())
