from __future__ import annotations

import os
from collections import deque
from pathlib import Path
from typing import Protocol

from querypilot.audit.types import QueryAuditRecord


class AuditSink(Protocol):
    def write(self, record: QueryAuditRecord) -> None:
        ...

    def recent(self, limit: int = 100) -> list[QueryAuditRecord]:
        ...


class InMemoryAuditSink:
    def __init__(self, max_records: int | None = None) -> None:
        if max_records is not None and max_records < 1:
            raise ValueError("max_records must be positive.")
        self.max_records = max_records
        self.records: list[QueryAuditRecord] = []

    def write(self, record: QueryAuditRecord) -> None:
        self.records.append(record)
        if self.max_records is not None and len(self.records) > self.max_records:
            del self.records[:-self.max_records]

    def recent(self, limit: int = 100) -> list[QueryAuditRecord]:
        return list(reversed(self.records[-limit:]))


class JSONLAuditSink:
    def __init__(self, path: str | Path, max_cached: int | None = None) -> None:
        self.path = Path(path)
        # Long-running servers pass max_cached so the in-memory copy stays bounded.
        self._records: deque[QueryAuditRecord] = deque(maxlen=max_cached)

    def write(self, record: QueryAuditRecord) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)) as handle:
            handle.write(record.model_dump_json() + "\n")
        self._records.append(record)

    def recent(self, limit: int = 100) -> list[QueryAuditRecord]:
        if self._records:
            return list(reversed(list(self._records)[-limit:]))
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()[-limit:]
        records = [QueryAuditRecord.model_validate_json(line) for line in lines]
        return list(reversed(records))
