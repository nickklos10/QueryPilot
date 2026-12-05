"""Verified query cache: approved question/SQL pairs served without a model call."""
from querypilot.verified.approval import (
    ImportResult,
    add_verified,
    approve_verified,
    checked_tables,
    propose_from_jsonl,
    propose_from_records,
)
from querypilot.verified.store import (
    APPROVED,
    DEFAULT_STORE_PATH,
    PROPOSED,
    Embedder,
    HashingEmbedder,
    VerifiedQuery,
    VerifiedStore,
    normalize_question,
    schema_fingerprints,
    table_fingerprint,
)

__all__ = [
    "APPROVED",
    "DEFAULT_STORE_PATH",
    "PROPOSED",
    "Embedder",
    "HashingEmbedder",
    "ImportResult",
    "VerifiedQuery",
    "VerifiedStore",
    "add_verified",
    "approve_verified",
    "checked_tables",
    "normalize_question",
    "propose_from_jsonl",
    "propose_from_records",
    "schema_fingerprints",
    "table_fingerprint",
]
