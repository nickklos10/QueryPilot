"""Verified query store: questions with SQL a person approved, kept in SQLite.

An approved entry answers its question directly (``QueryPilot.ask`` skips the
model, though the SQL still goes through validation, the access policy and
execution) and serves as a few-shot example for similar questions.

An entry may be scoped to one access policy (``policy``, the name of an
``access_policies`` rule): it then answers only callers under that policy, so
an answer approved for one group of users never reaches another. Entries
without a policy answer everyone, and their SQL still runs under each
caller's own policy.

Each entry records a fingerprint of every table its SQL reads (column names
and types). When a table changes, the entry is stale: it is still offered as
an example, never served directly.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from querypilot.core.types import DatabaseSchema, TableSchema

DEFAULT_STORE_PATH = Path(".querypilot") / "verified.db"

APPROVED = "approved"
PROPOSED = "proposed"

# Below this cosine similarity a stored question is not offered as an example.
DEFAULT_MIN_SIMILARITY = 0.35

_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS verified_queries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,
    normalized_question TEXT NOT NULL,
    sql TEXT NOT NULL,
    tables TEXT NOT NULL DEFAULT '[]',
    schema_fingerprint TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual'
);
CREATE INDEX IF NOT EXISTS verified_queries_question ON verified_queries (normalized_question);
"""
# Columns added after the first release, created on open when missing.
_ADDED_COLUMNS = {"policy": "TEXT"}


def normalize_question(question: str) -> str:
    """Lowercase, with punctuation removed and whitespace collapsed: the exact-hit key."""
    return " ".join(_NON_WORD.sub(" ", question.lower()).split())


def table_fingerprint(table: TableSchema) -> str:
    """A short hash of the table's column names and types, in order."""
    columns = [[column.name.lower(), (column.type or "").upper()] for column in table.columns]
    return hashlib.sha256(json.dumps(columns).encode()).hexdigest()[:16]


def schema_fingerprints(tables: Iterable[str], schema: DatabaseSchema) -> dict[str, str]:
    """``{qualified table name: fingerprint}`` for ``tables``; raises for a table ``schema`` lacks."""
    fingerprints: dict[str, str] = {}
    for name in tables:
        table = schema.get_table(name)
        if table is None:
            raise ValueError(f"Table {name!r} is not in the database schema.")
        fingerprints[table.qualified_name.lower()] = table_fingerprint(table)
    return fingerprints


@dataclass(frozen=True)
class VerifiedQuery:
    id: int
    question: str
    sql: str
    status: str
    tables: list[str] = field(default_factory=list)
    # Fingerprint of each table the SQL reads, taken when it was approved.
    schema_fingerprint: dict[str, str] = field(default_factory=dict)
    approved_by: str | None = None
    approved_at: datetime | None = None
    created_at: datetime | None = None
    # manual, audit or trace: where the entry came from.
    source: str = "manual"
    # The access policy whose callers it answers; None: every caller.
    policy: str | None = None

    @property
    def approved(self) -> bool:
        return self.status == APPROVED

    def is_stale(self, schema: DatabaseSchema) -> bool:
        """True when a table the SQL reads changed or is gone (or nothing was fingerprinted)."""
        if not self.schema_fingerprint:
            return True
        for name, fingerprint in self.schema_fingerprint.items():
            table = schema.get_table(name)
            if table is None or table_fingerprint(table) != fingerprint:
                return True
        return False

    def readable_in(self, schema: DatabaseSchema) -> bool:
        """True when every table the SQL reads is in ``schema`` (e.g. the caller's visible schema)."""
        return all(schema.get_table(name) is not None for name in self.tables)


class Embedder(Protocol):
    def embed(self, text: str) -> Sequence[float]: ...


class HashingEmbedder:
    """A local embedding that needs no model download and costs nothing per call.

    Word unigrams and bigrams plus character trigrams, hashed into a fixed
    number of dimensions and L2-normalized, so the dot product of two vectors is
    their cosine similarity. It matches rephrasings that share words ("top
    customers by revenue" / "which customers have the most revenue"); pass any
    object with ``embed(text) -> list[float]`` (e.g. a sentence-transformers
    wrapper) to ``VerifiedStore(embedder=...)`` for semantic matching.
    """

    def __init__(self, dimensions: int = 1024) -> None:
        self.dimensions = dimensions

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        words = normalize_question(text).split()
        features = list(words)
        features += [f"{a} {b}" for a, b in itertools.pairwise(words)]
        for word in words:
            padded = f" {word} "
            features += [f"#{padded[i:i + 3]}" for i in range(len(padded) - 2)]
        for feature in features:
            digest = hashlib.blake2b(feature.encode(), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            # Words count more than character trigrams.
            vector[index] += sign * (1.0 if feature[0] != "#" else 0.5)
        norm = math.sqrt(sum(value * value for value in vector))
        return [value / norm for value in vector] if norm else vector


class VerifiedStore:
    """Verified queries in a SQLite file (``":memory:"`` for a throwaway store)."""

    def __init__(self, path: str | Path = DEFAULT_STORE_PATH, *, embedder: Embedder | None = None) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.embedder: Embedder = embedder or HashingEmbedder()
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)
            present = {row[1] for row in self._conn.execute("PRAGMA table_info(verified_queries)")}
            for column, kind in _ADDED_COLUMNS.items():
                if column not in present:
                    self._conn.execute(f"ALTER TABLE verified_queries ADD COLUMN {column} {kind}")
        self._vectors: dict[int, Sequence[float]] = {}

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ writes

    def add(
        self,
        question: str,
        sql: str,
        *,
        tables: Iterable[str],
        schema_fingerprint: dict[str, str],
        approved_by: str | None = None,
        source: str = "manual",
        policy: str | None = None,
    ) -> VerifiedQuery:
        """Store an approved entry, replacing any entry for the same question and policy."""
        normalized = _require_question(question)
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM verified_queries WHERE normalized_question = ? AND policy IS ?", (normalized, policy)
            )
            cursor = self._conn.execute(
                "INSERT INTO verified_queries (question, normalized_question, sql, tables, "
                "schema_fingerprint, status, approved_by, approved_at, created_at, source, policy) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    question.strip(),
                    normalized,
                    _require_sql(sql),
                    json.dumps(sorted(set(tables))),
                    json.dumps(schema_fingerprint, sort_keys=True),
                    APPROVED,
                    approved_by,
                    now,
                    now,
                    source,
                    policy,
                ),
            )
            self._vectors.clear()
        return self._require(cursor.lastrowid)

    def propose(
        self, question: str, sql: str, *, source: str, policy: str | None = None
    ) -> VerifiedQuery | None:
        """Store an entry awaiting approval; None when the question already has one for ``policy``."""
        normalized = _require_question(question)
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT 1 FROM verified_queries WHERE normalized_question = ? AND policy IS ?", (normalized, policy)
            ).fetchone()
            if existing is not None:
                return None
            cursor = self._conn.execute(
                "INSERT INTO verified_queries (question, normalized_question, sql, status, "
                "created_at, source, policy) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (question.strip(), normalized, _require_sql(sql), PROPOSED, _now(), source, policy),
            )
        return self._require(cursor.lastrowid)

    def approve(
        self,
        entry_id: int,
        *,
        tables: Iterable[str],
        schema_fingerprint: dict[str, str],
        approved_by: str | None = None,
    ) -> VerifiedQuery:
        """Approve a proposed entry (or re-approve one, refreshing its fingerprint)."""
        entry = self._require(entry_id)
        now = _now()
        with self._lock, self._conn:
            # One entry per question and policy: an approval replaces any other entry for it.
            self._conn.execute(
                "DELETE FROM verified_queries WHERE normalized_question = ? AND policy IS ? AND id != ?",
                (normalize_question(entry.question), entry.policy, entry_id),
            )
            self._conn.execute(
                "UPDATE verified_queries SET status = ?, tables = ?, schema_fingerprint = ?, "
                "approved_by = ?, approved_at = ? WHERE id = ?",
                (
                    APPROVED,
                    json.dumps(sorted(set(tables))),
                    json.dumps(schema_fingerprint, sort_keys=True),
                    approved_by,
                    now,
                    entry_id,
                ),
            )
            self._vectors.clear()
        return self._require(entry_id)

    def remove(self, entry_ids: Iterable[int]) -> int:
        ids = list(entry_ids)
        if not ids:
            return 0
        with self._lock, self._conn:
            cursor = self._conn.execute(
                f"DELETE FROM verified_queries WHERE id IN ({', '.join('?' for _ in ids)})", ids
            )
            self._vectors.clear()
        return cursor.rowcount

    # ------------------------------------------------------------------ reads

    def get(self, entry_id: int) -> VerifiedQuery | None:
        rows = self._select("WHERE id = ?", (entry_id,))
        return rows[0] if rows else None

    def entries(self, status: str | None = None) -> list[VerifiedQuery]:
        """Every entry (or those with ``status``), oldest first."""
        if status is None:
            return self._select("ORDER BY id", ())
        return self._select("WHERE status = ? ORDER BY id", (status,))

    def exact(self, question: str, *, policy: str | None = None) -> list[VerifiedQuery]:
        """Approved entries for ``question`` that answer callers under ``policy``: those scoped
        to it first, then those for every caller, newest first."""
        return self._select(
            "WHERE normalized_question = ? AND status = ? AND (policy IS NULL OR policy IS ?) "
            "ORDER BY policy IS NULL, id DESC",
            (normalize_question(question), APPROVED, policy),
        )

    def similar(
        self,
        question: str,
        k: int = 3,
        *,
        min_similarity: float = DEFAULT_MIN_SIMILARITY,
        policy: str | None = None,
    ) -> list[tuple[VerifiedQuery, float]]:
        """The ``k`` approved entries closest to ``question`` that answer callers under
        ``policy``, best first, with their cosine scores.

        Stale entries are included: as examples they show how the question was
        answered even if a table has changed since.
        """
        if k <= 0:
            return []
        approved = [entry for entry in self.entries(APPROVED) if entry.policy in (None, policy)]
        if not approved:
            return []
        query = self.embedder.embed(question)
        scored = []
        for entry in approved:
            score = _cosine(query, self._vector(entry))
            if score >= min_similarity:
                scored.append((entry, score))
        scored.sort(key=lambda item: (-item[1], -item[0].id))
        return scored[:k]

    def __len__(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM verified_queries").fetchone()[0])

    # ------------------------------------------------------------------ internals

    def _vector(self, entry: VerifiedQuery) -> Sequence[float]:
        vector = self._vectors.get(entry.id)
        if vector is None:
            vector = self.embedder.embed(entry.question)
            self._vectors[entry.id] = vector
        return vector

    def _require(self, entry_id: int | None) -> VerifiedQuery:
        entry = self.get(entry_id) if entry_id is not None else None
        if entry is None:
            raise KeyError(f"No verified query with id {entry_id}.")
        return entry

    def _select(self, clause: str, params: tuple) -> list[VerifiedQuery]:
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM verified_queries {clause}", params).fetchall()
        return [_entry(row) for row in rows]


def _entry(row: sqlite3.Row) -> VerifiedQuery:
    return VerifiedQuery(
        id=row["id"],
        question=row["question"],
        sql=row["sql"],
        status=row["status"],
        tables=json.loads(row["tables"] or "[]"),
        schema_fingerprint=json.loads(row["schema_fingerprint"] or "{}"),
        approved_by=row["approved_by"],
        approved_at=_parse_time(row["approved_at"]),
        created_at=_parse_time(row["created_at"]),
        source=row["source"],
        policy=row["policy"],
    )


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


def _require_question(question: str) -> str:
    normalized = normalize_question(question or "")
    if not normalized:
        raise ValueError("A verified query needs a question.")
    return normalized


def _require_sql(sql: str) -> str:
    text = (sql or "").strip()
    if not text:
        raise ValueError("A verified query needs SQL.")
    return text


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None
