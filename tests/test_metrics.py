"""Metrics layer: compiler (golden SQL per dialect), routing in ask, tools, drafting, evals."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from querypilot import QueryPilot
from querypilot.access import AccessPolicy
from querypilot.cli import main
from querypilot.connectors.registry import _BACKEND_DIALECTS
from querypilot.core.types import (
    ColumnSchema,
    DatabaseSchema,
    ForeignKey,
    GeneratedSQL,
    MetricDefinition,
    MetricRequest,
    NamedMetric,
    TableSchema,
)
from querypilot.evals.pipeline import CaseResult
from querypilot.evals.report import render_terminal
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite
from querypilot.evals.suite_runner import _metric_stats, run_suite
from querypilot.generation.llm import (
    METRIC_JSON_SCHEMA,
    SQL_JSON_SCHEMA,
    AnthropicSQLGenerator,
    OpenAISQLGenerator,
)
from querypilot.generation.prompt_builder import build_sql_generation_prompt
from querypilot.metrics import TIME_GRAINS, MetricError, compile_metric
from querypilot.metrics.draft import draft_metrics, render_yaml
from querypilot.project import ProjectConfig, connect_project, load_project_config
from querypilot.verified import VerifiedStore, add_verified

GOLDEN = Path(__file__).parent / "golden" / "metrics"
DIALECTS = sorted(set(_BACKEND_DIALECTS.values()))

METRICS = {
    "revenue": MetricDefinition(
        description="Paid invoice revenue in dollars",
        sql="SUM(invoices.amount_cents) / 100.0",
        table="invoices",
        filters=["invoices.status = 'paid'"],
        dimensions=["accounts.segment", "plans.tier", "invoices.paid_at"],
        time_dimension="invoices.paid_at",
    ),
    "invoice_lines": MetricDefinition(sql="COUNT(*)", table="accounts", dimensions=["invoices.status"]),
}

DDL = """
CREATE TABLE plans (id INTEGER PRIMARY KEY, tier TEXT NOT NULL);
CREATE TABLE accounts (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, segment TEXT NOT NULL,
    plan_id INTEGER REFERENCES plans(id), ssn TEXT
);
CREATE TABLE invoices (
    id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(id),
    amount_cents INTEGER NOT NULL, status TEXT NOT NULL, paid_at DATE
);
"""
ROWS = [
    "INSERT INTO plans VALUES (1, 'pro'), (2, 'basic')",
    ("INSERT INTO accounts VALUES (1, 'Acme', 'enterprise', 1, '1'), (2, 'Globex', 'smb', 2, '2'),"
    " (3, 'Initech', 'smb', 2, '3')"),
    ("INSERT INTO invoices VALUES (1, 1, 10000, 'paid', '2026-01-15'), (2, 1, 5000, 'paid', '2026-02-03'),"
    " (3, 2, 2500, 'paid', '2026-02-20'), (4, 3, 999, 'open', '2026-02-21'),"
    " (5, 3, 1500, 'paid', '2026-04-01')"),
]


def _schema(dialect: str) -> DatabaseSchema:
    return DatabaseSchema(
        dialect=dialect,
        tables=[
            TableSchema(name="plans", columns=[ColumnSchema(name="id", type="INTEGER"), ColumnSchema(name="tier", type="TEXT")]),
            TableSchema(
                name="accounts",
                columns=[
                    ColumnSchema(name="id", type="INTEGER"),
                    ColumnSchema(name="segment", type="TEXT"),
                    ColumnSchema(name="plan_id", type="INTEGER"),
                ],
                foreign_keys=[ForeignKey(columns=["plan_id"], referred_table="plans", referred_columns=["id"])],
            ),
            TableSchema(
                name="invoices",
                columns=[
                    ColumnSchema(name="account_id", type="INTEGER"),
                    ColumnSchema(name="amount_cents", type="INTEGER"),
                    ColumnSchema(name="status", type="TEXT"),
                    ColumnSchema(name="paid_at", type="TIMESTAMP"),
                ],
                foreign_keys=[ForeignKey(columns=["account_id"], referred_table="accounts", referred_columns=["id"])],
            ),
        ],
    )


GOLDEN_REQUEST = MetricRequest(
    name="revenue",
    dimensions=["accounts.segment", "tier"],
    filters=[
        {"dimension": "accounts.segment", "op": "in", "values": ["enterprise", "smb"]},
        {"dimension": "invoices.paid_at", "op": ">=", "values": ["2026-01-01"]},
    ],
    time_grain="month",
    limit=10,
)


@pytest.fixture
def metrics_db(tmp_path: Path) -> str:
    path = tmp_path / "metrics.db"
    conn = sqlite3.connect(path)
    conn.executescript(DDL)
    for statement in ROWS:
        conn.execute(statement)
    conn.commit()
    conn.close()
    return f"sqlite:///{path}"


class _Scripted:
    def __init__(self, *outputs: GeneratedSQL) -> None:
        self.outputs = list(outputs)
        self.schemas: list[DatabaseSchema] = []
        self.repairs: list[list[str]] = []

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        self.schemas.append(schema)
        return self.outputs.pop(0)

    def repair(self, question, schema, max_rows, previous_sql, validation) -> GeneratedSQL:
        self.repairs.append(list(validation.errors))
        return self.outputs.pop(0)


def _named(name: str) -> NamedMetric:
    return NamedMetric(name=name, **METRICS[name].model_dump())


def _metric(**request: Any) -> GeneratedSQL:
    return GeneratedSQL(question="q", sql=None, metric=MetricRequest(**request))


def _client(url: str, *outputs: GeneratedSQL, **kwargs: Any) -> tuple[QueryPilot, _Scripted]:
    generator = _Scripted(*outputs)
    return QueryPilot.connect(url, generator=generator, metrics=METRICS, **kwargs), generator


# --------------------------------------------------------------------- compiler


@pytest.mark.parametrize("dialect", DIALECTS)
def test_compiled_sql_matches_golden_file(dialect: str) -> None:
    sql = compile_metric(GOLDEN_REQUEST, METRICS, _schema(dialect), max_rows=100).sql
    golden = GOLDEN / f"{dialect}.sql"
    if os.getenv("UPDATE_GOLDEN"):
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(sql + "\n")
    assert golden.read_text().strip() == sql


@pytest.mark.parametrize("grain", TIME_GRAINS)
def test_every_time_grain_runs_on_sqlite(metrics_db: str, grain: str) -> None:
    qp = QueryPilot.connect(metrics_db, metrics=METRICS)
    rows = qp.query_metric({"name": "revenue", "time_grain": grain}).rows
    assert sum(row["revenue"] for row in rows) == pytest.approx(190.0)
    assert all(row[f"paid_at_{grain}"] for row in rows)


def test_month_and_week_buckets_on_sqlite(metrics_db: str) -> None:
    qp = QueryPilot.connect(metrics_db, metrics=METRICS)
    months = {r["paid_at_month"]: r["revenue"] for r in qp.query_metric({"name": "revenue", "time_grain": "month"}).rows}
    weeks = [r["paid_at_week"] for r in qp.query_metric({"name": "revenue", "time_grain": "week"}).rows]
    quarters = [r["paid_at_quarter"] for r in qp.query_metric({"name": "revenue", "time_grain": "quarter"}).rows]

    assert months == {"2026-01-01": 100.0, "2026-02-01": 75.0, "2026-04-01": 15.0}
    assert weeks[0] == "2026-01-12"  # the Monday of 2026-01-15
    assert quarters == ["2026-01-01", "2026-04-01"]


def test_compiled_sql_runs_on_duckdb(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "metrics.duckdb"
    conn = duckdb.connect(str(path))
    conn.execute(DDL)
    for statement in ROWS:
        conn.execute(statement)
    conn.close()
    qp = QueryPilot.connect(f"duckdb:///{path}", metrics=METRICS)

    rows = qp.query_metric(GOLDEN_REQUEST).rows

    assert sum(row["revenue"] for row in rows) == pytest.approx(190.0)


def test_joins_follow_foreign_keys_through_a_bridge_table() -> None:
    sql = compile_metric(MetricRequest(name="revenue", dimensions=["tier"]), METRICS, _schema("postgres")).sql
    assert "LEFT JOIN accounts ON invoices.account_id = accounts.id" in sql
    assert "LEFT JOIN plans ON accounts.plan_id = plans.id" in sql


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        ({"name": "profit"}, "Unknown metric 'profit'; available metrics"),
        ({"name": "revenue", "dimensions": ["accounts.ssn"]}, "has no dimension 'accounts.ssn'"),
        ({"name": "revenue", "time_grain": "decade"}, "Unknown time_grain"),
        ({"name": "invoice_lines", "time_grain": "month"}, "has no time_dimension"),
        ({"name": "revenue", "filters": [{"dimension": "segment", "op": "like", "values": ["a"]}]}, "Unknown filter op"),
        ({"name": "revenue", "filters": [{"dimension": "segment", "op": "between", "values": ["a"]}]}, "two values"),
        # Joining invoices from accounts would count each account once per invoice.
        ({"name": "invoice_lines", "dimensions": ["status"]}, "one-to-many"),
    ],
)
def test_bad_requests_say_what_to_change(request_: dict[str, Any], message: str) -> None:
    with pytest.raises(MetricError, match=message):
        compile_metric(MetricRequest(**request_), METRICS, _schema("sqlite"))


def test_numeric_filter_values_are_numbers_and_strings_are_quoted() -> None:
    metrics = {"revenue": METRICS["revenue"].model_copy(update={"dimensions": ["invoices.amount_cents", "accounts.segment"]})}
    request = MetricRequest(
        name="revenue",
        filters=[
            {"dimension": "amount_cents", "op": ">", "values": ["500"]},
            {"dimension": "segment", "op": "=", "values": ["O'Brien"]},
        ],
    )
    sql = compile_metric(request, metrics, _schema("postgres")).sql
    assert "invoices.amount_cents > 500" in sql
    assert "accounts.segment = 'O''Brien'" in sql


# --------------------------------------------------------------------- validation and access policy


def test_metric_query_goes_through_the_validator_and_access_policy(metrics_db: str) -> None:
    filtered = QueryPilot.connect(metrics_db, metrics=METRICS, access_policy=AccessPolicy(row_filters={"invoices": "account_id = 3"}))
    result = filtered.query_metric({"name": "revenue", "dimensions": ["segment"]})
    assert result.rows == [{"segment": "smb", "revenue": 15.0}]
    assert "account_id = 3" in result.sql

    blocked = QueryPilot.connect(metrics_db, metrics=METRICS, access_policy=AccessPolicy(blocked_columns={"accounts": ["segment"]}))
    with pytest.raises(MetricError, match="not in table"):
        blocked.query_metric({"name": "revenue", "dimensions": ["segment"]})

    hidden = QueryPilot.connect(metrics_db, metrics=METRICS, blocked_tables=["plans"])
    assert "revenue" not in {m.name for m in hidden.visible_metrics()}
    with pytest.raises(MetricError, match="Unknown metric"):
        hidden.compile_metric({"name": "revenue"})


def test_metric_sql_is_still_validated(metrics_db: str) -> None:
    bad = {"oops": MetricDefinition(sql="SUM(invoices.amount_cents)", table="invoices", filters=["1 = 1; DROP TABLE invoices"])}
    qp = QueryPilot.connect(metrics_db, metrics=bad)
    with pytest.raises((MetricError, ValueError)):
        qp.query_metric({"name": "oops"})


# --------------------------------------------------------------------- routing in ask


def test_ask_answers_through_a_metric(metrics_db: str) -> None:
    qp, generator = _client(metrics_db, _metric(name="revenue", dimensions=["segment"]))

    answer = qp.ask("Revenue by segment")

    assert answer.metric == "revenue"
    assert answer.rows == [{"segment": "enterprise", "revenue": 150.0}, {"segment": "smb", "revenue": 40.0}]
    assert generator.schemas[0].metrics[0].name == "revenue"
    ask = next(r for r in qp.get_audit_records() if r.operation == "ask")
    assert ask.metric == "revenue"


def test_router_falls_back_to_raw_sql_when_no_metric_fits(metrics_db: str) -> None:
    qp, _ = _client(metrics_db, GeneratedSQL(question="q", sql="SELECT name FROM accounts ORDER BY name"))

    answer = qp.ask("Account names")

    assert answer.metric is None
    assert [row["name"] for row in answer.rows] == ["Acme", "Globex", "Initech"]


def test_bad_metric_request_is_sent_back_for_repair(metrics_db: str) -> None:
    qp, generator = _client(
        metrics_db,
        _metric(name="revenue", dimensions=["region"]),
        _metric(name="revenue", dimensions=["segment"]),
    )

    answer = qp.ask("Revenue by region")

    assert answer.metric == "revenue"
    assert "has no dimension 'region'" in generator.repairs[0][0]


def test_metrics_go_into_the_cached_context() -> None:
    schema = _schema("sqlite").model_copy(update={"metrics": [_named("revenue")]})
    prompt = build_sql_generation_prompt("q1", schema, 10)
    other = build_sql_generation_prompt("q2", schema, 10)

    assert prompt.metrics is True
    assert prompt.context == other.context
    assert "- revenue: Paid invoice revenue in dollars. = SUM(invoices.amount_cents) / 100.0 from invoices" in prompt.context
    assert '"metric": {"name"' in prompt.instructions
    assert "metric" not in build_sql_generation_prompt("q", _schema("sqlite"), 10).instructions.lower()


def test_llm_generators_parse_metric_requests() -> None:
    text = json.dumps({"sql": None, "metric": {"name": "revenue", "dimensions": ["segment"], "filters": [],
                                                "time_grain": None, "limit": None}, "explanation": "x"})
    block = SimpleNamespace(type="text", text=text)
    messages = SimpleNamespace(create=lambda **_: SimpleNamespace(content=[block], stop_reason="end_turn", usage=None))
    generated = AnthropicSQLGenerator(client=SimpleNamespace(messages=messages), model="claude-haiku-5-5").generate(
        "q", _schema("sqlite"), 10
    )
    assert generated.sql is None and generated.metric == MetricRequest(name="revenue", dimensions=["segment"])

    calls: list[dict[str, Any]] = []

    def create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(output_text=text)

    openai = OpenAISQLGenerator(client=SimpleNamespace(responses=SimpleNamespace(create=create)))
    openai.generate("q", _schema("sqlite"), 10)
    with_metrics = _schema("sqlite").model_copy(update={"metrics": [_named("revenue")]})
    openai.generate("q", with_metrics, 10)
    assert calls[0]["text"]["format"]["name"] == SQL_JSON_SCHEMA["name"]
    assert calls[1]["text"]["format"]["name"] == METRIC_JSON_SCHEMA["name"]


# --------------------------------------------------------------------- config, tools, CLI


def test_metrics_load_from_querypilot_yaml(metrics_db: str, tmp_path: Path) -> None:
    config_path = tmp_path / "querypilot.yaml"
    config_path.write_text(
        f"database_url: {metrics_db}\n"
        "metrics:\n"
        "  revenue:\n"
        "    sql: SUM(invoices.amount_cents) / 100.0\n"
        "    table: invoices\n"
        "    filters: [\"invoices.status = 'paid'\"]\n"
        "    dimensions: [accounts.segment]\n"
    )
    config = load_project_config(config_path)
    qp = connect_project(config, generator=_Scripted())

    assert set(qp.metrics) == {"revenue"}
    assert qp.query_metric({"name": "revenue"}).rows == [{"revenue": 190.0}]
    assert qp.with_audit_metadata(None).metrics == qp.metrics
    with pytest.raises(ValueError):
        ProjectConfig.model_validate({"metrics": {"x": {"sql": "COUNT(*)", "table": "t", "dimension": []}}})


def test_metric_tools_are_advertised_only_with_metrics(metrics_db: str) -> None:
    assert "list_metrics" not in QueryPilot.connect(metrics_db).toolkit().tool_names
    toolkit = QueryPilot.connect(metrics_db, metrics=METRICS).toolkit()
    assert {"list_metrics", "query_metric"} <= set(toolkit.tool_names)

    listed = toolkit.dispatch("list_metrics", {})
    result = toolkit.dispatch(
        "query_metric",
        {"metric": "revenue", "dimensions": ["segment"], "filters": [{"dimension": "segment", "op": "=", "values": ["smb"]}]},
    )
    error = toolkit.dispatch("query_metric", {"metric": "revenue", "dimensions": ["region"]})

    assert [m["name"] for m in listed["metrics"]] == ["revenue", "invoice_lines"]
    assert result["ok"] and result["metric"] == "revenue" and result["rows"] == [["smb", 40.0]]
    assert error["ok"] is False and "list_metrics" in error["hints"][0]
    spec = next(t for t in toolkit.tools if t.name == "query_metric").parameters
    assert spec["required"] == ["metric"]


def test_mcp_registers_metric_tools_read_only(metrics_db: str) -> None:
    from querypilot.mcp.server import create_mcp_server

    registered: dict[str, Any] = {}

    class Server:
        def __init__(self, name: str, **kwargs: Any) -> None:
            pass

        def tool(self, **options: Any):
            def decorator(func):
                registered[options["name"]] = (options, func)
                return func

            return decorator

    create_mcp_server(QueryPilot.connect(metrics_db, metrics=METRICS), fastmcp_cls=Server)

    options, function = registered["query_metric"]
    hints = options["annotations"]
    hints = hints if isinstance(hints, dict) else hints.model_dump(by_alias=True)
    assert hints["readOnlyHint"] is True
    assert json.loads(function("revenue", dimensions=["segment"]))["ok"] is True
    assert json.loads(registered["list_metrics"][1]())["ok"] is True


def test_metrics_init_drafts_from_frequent_aggregations(metrics_db: str, tmp_path: Path) -> None:
    qp = QueryPilot.connect(metrics_db)
    store = VerifiedStore(tmp_path / "v.db")
    add_verified(qp, store, "Revenue by segment", "SELECT a.segment, SUM(i.amount_cents) / 100.0 AS revenue "
                 "FROM invoices i JOIN accounts a ON a.id = i.account_id WHERE i.status = 'paid' GROUP BY a.segment")
    add_verified(qp, store, "Revenue since March", "SELECT SUM(amount_cents) / 100.0 FROM invoices "
                 "WHERE status = 'paid' AND paid_at >= '2026-03-01'")
    add_verified(qp, store, "Accounts", "SELECT COUNT(*) FROM accounts")

    drafts = draft_metrics(store.entries(), qp.get_schema())

    revenue = drafts[0]
    assert (revenue.name, revenue.count) == ("sum_amount_cents", 2)
    assert revenue.definition.sql == "SUM(invoices.amount_cents) / 100.0"
    assert revenue.definition.filters == ["invoices.status = 'paid'"]
    assert revenue.definition.dimensions == ["accounts.segment", "invoices.paid_at"]
    assert revenue.definition.time_dimension == "invoices.paid_at"
    assert drafts[1].name == "count_accounts"
    loaded = load_from_yaml(render_yaml(drafts, source_count=3), tmp_path)
    assert QueryPilot.connect(metrics_db, metrics=loaded).query_metric({"name": "sum_amount_cents"}).rows == [
        {"sum_amount_cents": 190.0}
    ]


def load_from_yaml(text: str, tmp_path: Path) -> dict[str, MetricDefinition]:
    path = tmp_path / "draft.yaml"
    path.write_text(text)
    return load_project_config(path).metrics


def test_cli_metrics_init_and_list(metrics_db: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store_path = tmp_path / "v.db"
    add_verified(QueryPilot.connect(metrics_db), VerifiedStore(store_path), "Revenue",
                 "SELECT SUM(amount_cents) FROM invoices WHERE status = 'paid'")
    output = tmp_path / "draft.yaml"
    assert main(["metrics", "init", "--db", metrics_db, "--store", str(store_path), "--output", str(output)]) == 0
    assert "sum_amount_cents" in output.read_text()

    config = tmp_path / "querypilot.yaml"
    config.write_text(f"database_url: {metrics_db}\n" + output.read_text().split("\n", 2)[2])
    capsys.readouterr()
    assert main(["metrics", "list", "--config", str(config)]) == 0
    assert "sum_amount_cents: ok" in capsys.readouterr().out


# --------------------------------------------------------------------- evals


def test_suite_metrics_run_and_report(metrics_db: str) -> None:
    suite = BenchmarkSuite(
        name="metrics",
        fixture_db=metrics_db,
        metrics=METRICS,
        cases=[
            BenchmarkCase(id="seg", question="Revenue by segment",
                          gold_sql="SELECT a.segment, SUM(i.amount_cents) / 100.0 AS revenue FROM invoices i JOIN accounts a "
                                   "ON a.id = i.account_id WHERE i.status = 'paid' GROUP BY a.segment"),
            BenchmarkCase(id="raw", question="Names", gold_sql="SELECT name FROM accounts"),
        ],
    )
    outputs = {"Revenue by segment": _metric(name="revenue", dimensions=["segment"]),
               "Names": GeneratedSQL(question="q", sql="SELECT name FROM accounts")}

    class ByQuestion:
        def generate(self, question, schema, max_rows):
            return outputs[question]

    def factory(case):
        return QueryPilot.connect(metrics_db, generator=ByQuestion(), metrics=suite.metrics)

    report = run_suite(suite, qp_factory=factory)

    assert [r.metric for r in report.case_results] == ["revenue", None]
    assert (report.metric_answers, report.metric_answer_rate, report.metric_correct) == (1, 0.5, 1)
    assert "metrics layer         1 answered through a metric (50.0% of questions, 1 correct)" in render_terminal(
        report, color=False
    )
    assert _metric_stats([CaseResult(id="x", passed=True, question="q")]) == {}
