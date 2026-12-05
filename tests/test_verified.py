"""Verified query cache: exact hits, staleness, access policy, few-shot examples, CLI, evals."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from querypilot import QueryPilot, VerifiedStore
from querypilot.access import AccessPolicy
from querypilot.audit.types import QueryAuditRecord
from querypilot.cli import main
from querypilot.core.types import DatabaseSchema, GeneratedSQL, QueryExample
from querypilot.evals.pipeline import CaseResult, StageTimings
from querypilot.evals.replay import replay_from_verified
from querypilot.evals.report import render_terminal
from querypilot.evals.suite_runner import run_suite
from querypilot.generation.prompt_builder import build_sql_generation_prompt
from querypilot.project import ProjectConfig, VerifiedSettings, connect_project
from querypilot.verified import (
    HashingEmbedder,
    add_verified,
    approve_verified,
    normalize_question,
    propose_from_records,
)

REVENUE_SQL = "SELECT customer_name, revenue FROM customers ORDER BY revenue DESC"
REVENUE_QUESTION = "Which customers have the most revenue?"


class _NoModel:
    """A generator that fails the test if it is called."""

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        raise AssertionError("the model was called")


class _Recording:
    def __init__(self, sql: str = "SELECT customer_name FROM customers") -> None:
        self.sql = sql
        self.schemas: list[DatabaseSchema] = []

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        self.schemas.append(schema)
        return GeneratedSQL(question=question, sql=self.sql)


def _client(url: str, store: VerifiedStore, generator: Any = None, **kwargs: Any) -> QueryPilot:
    return QueryPilot.connect(url, generator=generator or _NoModel(), verified=store, **kwargs)


@pytest.fixture
def store() -> VerifiedStore:
    return VerifiedStore(":memory:")


@pytest.fixture
def approved(demo_db_url: str, store: VerifiedStore):
    return add_verified(QueryPilot.connect(demo_db_url), store, REVENUE_QUESTION, REVENUE_SQL, approved_by="ana")


# --------------------------------------------------------------------- store


@pytest.mark.parametrize(
    "variant",
    [
        "which customers have the most revenue",
        "  Which customers have the MOST revenue?!  ",
        "Which customers, have the most revenue.",
    ],
)
def test_questions_match_ignoring_case_whitespace_and_punctuation(variant: str) -> None:
    assert normalize_question(variant) == normalize_question(REVENUE_QUESTION)


def test_add_records_tables_fingerprints_and_approver(approved) -> None:
    assert approved.status == "approved"
    assert approved.tables == ["customers"]
    assert set(approved.schema_fingerprint) == {"customers"}
    assert approved.approved_by == "ana" and approved.approved_at is not None


def test_add_rejects_sql_that_fails_validation(demo_db_url: str, store: VerifiedStore) -> None:
    qp = QueryPilot.connect(demo_db_url)
    with pytest.raises(ValueError, match="validation failed"):
        add_verified(qp, store, "Delete everyone", "DELETE FROM customers")
    assert len(store) == 0


def test_adding_the_same_question_replaces_the_entry(demo_db_url: str, store: VerifiedStore, approved) -> None:
    newer = add_verified(
        QueryPilot.connect(demo_db_url), store, "which customers have the most revenue", REVENUE_SQL + " LIMIT 3"
    )
    assert [entry.id for entry in store.entries()] == [newer.id]


def test_store_persists_to_a_file(tmp_path: Path, demo_db_url: str) -> None:
    path = tmp_path / "nested" / "verified.db"
    add_verified(QueryPilot.connect(demo_db_url), VerifiedStore(path), REVENUE_QUESTION, REVENUE_SQL)
    assert [entry.sql for entry in VerifiedStore(path).exact(REVENUE_QUESTION)] == [REVENUE_SQL]


def test_local_embedder_ranks_rephrasings_above_unrelated_questions(store: VerifiedStore) -> None:
    for question in (REVENUE_QUESTION, "How many invoices are unpaid?", "List churn risk scores by segment"):
        store.add(question, "SELECT 1", tables=[], schema_fingerprint={})

    ranked = store.similar("top customers by revenue", k=3, min_similarity=0.0)

    assert ranked[0][0].question == REVENUE_QUESTION
    assert ranked[0][1] > ranked[1][1]
    embedder = HashingEmbedder()
    assert sum(v * v for v in embedder.embed("anything at all")) == pytest.approx(1.0)


# --------------------------------------------------------------------- exact hits


def test_exact_hit_answers_without_a_model_call(demo_db_url: str, store: VerifiedStore, approved) -> None:
    qp = _client(demo_db_url, store)

    answer = qp.ask("which customers have the MOST revenue")

    assert answer.verified_id == approved.id
    assert answer.generated_sql == REVENUE_SQL
    assert answer.rows[0]["customer_name"] == "Acme Corp"
    # Still validated: the validator's row limit is applied.
    assert answer.sql.endswith("LIMIT 100")
    operations = [record.operation for record in qp.get_audit_records()]
    assert "generate_sql" not in operations
    ask = next(record for record in qp.get_audit_records() if record.operation == "ask")
    assert ask.verified_id == approved.id


def test_proposed_entries_are_never_served(demo_db_url: str, store: VerifiedStore) -> None:
    store.propose(REVENUE_QUESTION, REVENUE_SQL, source="audit")
    generator = _Recording()

    answer = _client(demo_db_url, store, generator).ask(REVENUE_QUESTION)

    assert answer.verified_id is None and len(generator.schemas) == 1


def test_stale_entry_is_never_served_but_is_still_an_example(
    demo_db_url: str, store: VerifiedStore, approved, tmp_path: Path
) -> None:
    conn = sqlite3.connect(tmp_path / "demo.db")
    conn.execute("ALTER TABLE customers ADD COLUMN region TEXT")
    conn.commit()
    conn.close()
    generator = _Recording()
    qp = _client(demo_db_url, store, generator, verified_examples=3)

    assert approved.is_stale(qp.get_schema())
    assert qp.find_verified(REVENUE_QUESTION) is None
    answer = qp.ask(REVENUE_QUESTION)

    assert answer.verified_id is None
    assert generator.schemas[0].examples == [QueryExample(question=REVENUE_QUESTION, sql=REVENUE_SQL)]


def test_access_policy_applies_to_cached_sql(demo_db_url: str, store: VerifiedStore, approved) -> None:
    generator = _Recording()
    qp = _client(
        demo_db_url, store, generator, access_policy=AccessPolicy(blocked_columns={"customers": ["revenue"]})
    )

    answer = qp.ask(REVENUE_QUESTION)

    # The cached SQL reads a blocked column: it is turned down and the model answers.
    assert answer.verified_id is None
    assert answer.generated_sql == "SELECT customer_name FROM customers"
    assert len(generator.schemas) == 1
    rejected = next(r for r in qp.get_audit_records() if r.operation == "verified_query")
    assert rejected.verified_id == approved.id and "validation failed" in (rejected.error or "")


def test_row_filters_apply_to_cached_sql(demo_db_url: str, store: VerifiedStore, approved) -> None:
    qp = _client(demo_db_url, store, access_policy=AccessPolicy(row_filters={"customers": "arr < 50000"}))

    answer = qp.ask(REVENUE_QUESTION)

    assert answer.verified_id == approved.id
    assert [row["customer_name"] for row in answer.rows] == ["Initech"]


def test_entries_reading_hidden_tables_are_neither_served_nor_shown(demo_db_url: str, store: VerifiedStore) -> None:
    add_verified(QueryPilot.connect(demo_db_url), store, "Invoice count", "SELECT COUNT(*) AS n FROM invoices")
    generator = _Recording()
    qp = _client(demo_db_url, store, generator, allowed_tables=["customers"], verified_examples=3)

    assert qp.find_verified("Invoice count") is None
    assert qp.verified_examples_for("invoice count") == []
    qp.ask("Invoice count")
    assert generator.schemas[0].examples == []


def test_examples_are_off_by_default(demo_db_url: str, store: VerifiedStore, approved) -> None:
    generator = _Recording()
    _client(demo_db_url, store, generator).ask("top customers by revenue")

    assert generator.schemas[0].examples == []


def test_examples_follow_the_cacheable_context() -> None:
    schema = DatabaseSchema(dialect="sqlite", examples=[QueryExample(question="q0", sql="SELECT 0")])
    plain = build_sql_generation_prompt("q1", schema.model_copy(update={"examples": []}), 10)
    prompt = build_sql_generation_prompt("q1", schema, 10)

    assert prompt.context == plain.context
    assert prompt.request.startswith("Verified examples")
    assert "Example question: q0\nExample SQL:\nSELECT 0" in prompt.request
    assert prompt.request.endswith("Question: q1")
    assert "examples" not in schema.model_dump()


# --------------------------------------------------------------------- import and approval


def _ask_record(question: str, sql: str, **overrides: Any) -> QueryAuditRecord:
    fields: dict[str, Any] = {
        "operation": "ask",
        "question": question,
        "sql": sql,
        "rewritten_sql": sql + " LIMIT 100",
        "valid": True,
        "executed": True,
        "row_count": 3,
    }
    fields.update(overrides)
    return QueryAuditRecord(**fields)


def test_import_proposes_successful_unmasked_asks(store: VerifiedStore) -> None:
    records = [
        _ask_record(REVENUE_QUESTION, REVENUE_SQL),
        _ask_record("which customers have the most revenue", REVENUE_SQL),  # duplicate
        _ask_record("Failed", "SELECT nope", error="boom", executed=False),
        _ask_record("Empty", "SELECT 1", row_count=0),
        _ask_record("Masked", "SELECT 1", access_policy={"row_filters": {"customers": "x"}}),
    ]

    result = propose_from_records(store, records, source="audit")

    assert [entry.question for entry in result.proposed] == [REVENUE_QUESTION]
    assert result.proposed[0].sql == REVENUE_SQL  # as written, not the rewrite
    assert (result.duplicates, result.ineligible) == (1, 3)
    assert store.exact(REVENUE_QUESTION) == []  # proposed, not approved


def test_approval_validates_and_fingerprints(demo_db_url: str, store: VerifiedStore) -> None:
    good = store.propose(REVENUE_QUESTION, REVENUE_SQL, source="trace")
    bad = store.propose("Bad", "SELECT missing FROM customers", source="trace")
    qp = QueryPilot.connect(demo_db_url)

    approved = approve_verified(qp, store, good.id, approved_by="ana")
    with pytest.raises(ValueError):
        approve_verified(qp, store, bad.id)

    assert approved.approved and approved.schema_fingerprint and approved.source == "trace"
    assert store.get(bad.id).status == "proposed"


def test_cli_add_import_list_approve_remove(
    demo_db_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store_path = tmp_path / "verified.db"
    common = ["--store", str(store_path), "--db", demo_db_url]
    assert main(["verified", "add", "--question", "Customer count", "--sql", "SELECT COUNT(*) FROM customers",
                 "--approved-by", "ana", *common]) == 0
    with pytest.raises(SystemExit, match="Not added"):
        main(["verified", "add", "--question", "Drop", "--sql", "DROP TABLE customers", *common])

    chains = tmp_path / "chains.jsonl"
    chains.write_text(_ask_record(REVENUE_QUESTION, REVENUE_SQL, app_name="trace-unknown_column")
                      .model_dump_json() + "\n")
    assert main(["verified", "import", "--trace-chains", str(chains), "--store", str(store_path)]) == 0
    assert "Proposed 1 entries" in capsys.readouterr().out

    assert main(["verified", "list", "--json", *common]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(e["status"], e["stale"], e["source"]) for e in listed] == [
        ("approved", False, "manual"),
        ("proposed", None, "trace"),
    ]

    assert main(["verified", "approve", "--all", *common]) == 0
    assert all(entry.approved for entry in VerifiedStore(store_path).entries())
    assert main(["verified", "remove", str(listed[0]["id"]), "--store", str(store_path)]) == 0
    assert len(VerifiedStore(store_path)) == 1


def test_project_config_connects_the_store(demo_db_url: str, tmp_path: Path, approved, store) -> None:
    path = tmp_path / "v.db"
    add_verified(QueryPilot.connect(demo_db_url), VerifiedStore(path), REVENUE_QUESTION, REVENUE_SQL)
    config = ProjectConfig(database_url=demo_db_url, verified=VerifiedSettings(path=str(path), examples=2))

    qp = connect_project(config, generator=_NoModel())

    assert qp.verified is not None and qp.verified_examples == 2
    assert qp.ask(REVENUE_QUESTION).verified_id is not None
    assert qp.with_audit_metadata(None).verified is qp.verified


# --------------------------------------------------------------------- tools


def test_find_verified_query_tool_is_advertised_only_with_a_store(
    demo_db_url: str, store: VerifiedStore, approved
) -> None:
    assert "find_verified_query" not in QueryPilot.connect(demo_db_url).toolkit().tool_names
    toolkit = _client(demo_db_url, store).toolkit()
    assert "find_verified_query" in toolkit.tool_names

    hit = toolkit.dispatch("find_verified_query", {"question": "which customers have the most revenue"})
    near = toolkit.dispatch("find_verified_query", {"question": "top customers by revenue"})

    assert hit["ok"] and hit["match"]["sql"] == REVENUE_SQL and hit["match"]["approved_by"] == "ana"
    assert near["match"] is None and near["similar"][0]["sql"] == REVENUE_SQL


def test_ask_database_flags_verified_answers(demo_db_url: str, store: VerifiedStore, approved) -> None:
    toolkit = _client(demo_db_url, store).toolkit(include_ask=True)
    assert toolkit.dispatch("ask_database", {"question": REVENUE_QUESTION})["verified"] is True


def test_mcp_exposes_the_tool_read_only(demo_db_url: str, store: VerifiedStore, approved) -> None:
    from querypilot.mcp.server import create_mcp_server

    registered: dict[str, dict[str, Any]] = {}

    class Server:
        def __init__(self, name: str, **kwargs: Any) -> None:
            pass

        def tool(self, **options: Any):
            def decorator(func):
                registered[options["name"]] = options
                return func

            return decorator

    create_mcp_server(_client(demo_db_url, store), fastmcp_cls=Server)

    annotations = registered["find_verified_query"]["annotations"]
    hints = annotations if isinstance(annotations, dict) else annotations.model_dump(by_alias=True)
    assert hints["readOnlyHint"] is True


# --------------------------------------------------------------------- evals


def test_replay_uses_approved_fresh_entries_as_gold(demo_db_url: str, store: VerifiedStore, approved) -> None:
    store.propose("Pending", "SELECT 1", source="audit")
    stale = store.add("Old", "SELECT 1 FROM customers", tables=["customers"], schema_fingerprint={"customers": "x"})
    schema = QueryPilot.connect(demo_db_url).get_schema()

    suite = replay_from_verified(store, fixture_db=demo_db_url, schema=schema)
    with_stale = replay_from_verified(store, fixture_db=demo_db_url, schema=schema, include_stale=True)

    assert [(c.question, c.gold_sql, c.source) for c in suite.cases] == [(REVENUE_QUESTION, REVENUE_SQL, "verified")]
    assert {c.id for c in with_stale.cases} == {f"verified-{approved.id}", f"verified-{stale.id}"}


def test_eval_report_shows_hit_rate_and_cached_latency(demo_db_url: str, store: VerifiedStore, approved) -> None:
    suite = replay_from_verified(store, fixture_db=demo_db_url)
    suite.cases.append(suite.cases[0].model_copy(update={"id": "miss", "question": "Customer names"}))

    def factory(case):
        return _client(demo_db_url, store, _Recording(REVENUE_SQL))

    report = run_suite(suite, qp_factory=factory)

    assert (report.verified_hits, report.verified_hit_rate) == (1, 0.5)
    assert report.avg_verified_answer_ms is not None and report.avg_generated_answer_ms is not None
    assert [r.verified_hit for r in report.case_results] == [True, False]
    # No model call, so a hit costs nothing even when the tracker cannot count calls.
    assert (report.case_results[0].estimated_cost_usd, report.case_results[0].cost_known) == (0.0, True)
    assert "verified cache        50.0% hit (1 of 2, no model call)" in render_terminal(report, color=False)


def test_report_has_no_verified_stats_without_a_store() -> None:
    from querypilot.evals.suite_runner import _verified_stats

    assert _verified_stats([CaseResult(id="a", passed=True, timings=StageTimings())]) == {}
