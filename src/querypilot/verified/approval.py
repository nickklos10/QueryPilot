"""Adding, importing and approving verified queries against a live database."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from querypilot.audit.types import QueryAuditRecord
from querypilot.verified.store import VerifiedQuery, VerifiedStore, schema_fingerprints

if TYPE_CHECKING:
    from querypilot.core.client import QueryPilot


def checked_tables(qp: QueryPilot, sql: str) -> tuple[list[str], dict[str, str]]:
    """The tables ``sql`` reads and their fingerprints; raises ``ValueError`` when it fails validation.

    The SQL is validated with ``qp``'s full configuration (read-only rules,
    allowed and blocked tables, access policy), so nothing is approved that
    the client would refuse to run.
    """
    validation = qp.validate_sql(sql)
    if not validation.valid:
        raise ValueError("SQL validation failed: " + ("; ".join(validation.errors) or "unknown error"))
    schema = qp.get_schema()
    tables = []
    for name in validation.tables:
        table = schema.get_table(name)
        if table is not None:
            tables.append(table.qualified_name.lower())
    if not tables:
        raise ValueError("The SQL reads no table of the database.")
    return tables, schema_fingerprints(tables, schema)


def add_verified(
    qp: QueryPilot,
    store: VerifiedStore,
    question: str,
    sql: str,
    *,
    approved_by: str | None = None,
    source: str = "manual",
    policy: str | None = None,
) -> VerifiedQuery:
    """Validate ``sql`` and store it as the approved answer to ``question``.

    ``policy`` scopes the entry to callers under that access policy; None serves everyone.
    """
    tables, fingerprints = checked_tables(qp, sql)
    return store.add(
        question,
        sql,
        tables=tables,
        schema_fingerprint=fingerprints,
        approved_by=approved_by,
        source=source,
        policy=policy,
    )


def approve_verified(
    qp: QueryPilot,
    store: VerifiedStore,
    entry_id: int,
    *,
    approved_by: str | None = None,
) -> VerifiedQuery:
    """Validate a stored entry's SQL against the current schema and approve it."""
    entry = store.get(entry_id)
    if entry is None:
        raise KeyError(f"No verified query with id {entry_id}.")
    tables, fingerprints = checked_tables(qp, entry.sql)
    return store.approve(entry_id, tables=tables, schema_fingerprint=fingerprints, approved_by=approved_by)


@dataclass(frozen=True)
class ImportResult:
    proposed: list[VerifiedQuery]
    # Eligible records whose question already had an entry.
    duplicates: int
    # Records that are not a successful, unmasked ask with rows.
    ineligible: int


def propose_from_jsonl(store: VerifiedStore, path: str | Path, *, source: str) -> ImportResult:
    """Propose the successful asks in an audit JSONL file (or ``trace doctor --export-replay`` output).

    Uses the same eligibility rules as ``querypilot eval replay``: an ``ask``
    that ran without error, returned rows and had no access policy applied
    (masked or row-filtered results are not safe to share as a verified answer).
    """
    from querypilot.evals.replay import _read_jsonl

    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"JSONL file not found: {target}")
    return propose_from_records(store, _read_jsonl(target), source=source)


def propose_from_records(
    store: VerifiedStore, records: Iterable[QueryAuditRecord], *, source: str
) -> ImportResult:
    from querypilot.evals.replay import _eligible

    proposed: list[VerifiedQuery] = []
    duplicates = ineligible = 0
    for record in records:
        if not _eligible(
            record, only_successful=True, skip_masked=True, skip_empty_results=True, min_row_count=1
        ):
            ineligible += 1
            continue
        # The SQL as written, not the validator's rewrite: serving it validates it again.
        sql = record.sql or record.rewritten_sql
        assert record.question is not None and sql is not None
        # An answer seen under one caller's policy is proposed for that policy only.
        entry = store.propose(record.question, sql, source=source, policy=record.policy)
        if entry is None:
            duplicates += 1
        else:
            proposed.append(entry)
    return ImportResult(proposed=proposed, duplicates=duplicates, ineligible=ineligible)
