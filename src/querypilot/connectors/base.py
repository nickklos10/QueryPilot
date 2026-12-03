from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence

from querypilot.core.types import DatabaseSchema


class BaseConnector(ABC):
    def __init__(self, database_url: str, timeout_seconds: int = 10) -> None:
        self.database_url = database_url
        self.timeout_seconds = timeout_seconds

    @abstractmethod
    def get_schema(self) -> DatabaseSchema:
        raise NotImplementedError

    @abstractmethod
    def execute_readonly(self, sql: str) -> tuple[list[dict], int]:
        raise NotImplementedError

    @staticmethod
    def rows_to_dicts(keys: Sequence[str], rows: Sequence[Sequence[object]]) -> list[dict]:
        """Keep every column by position, suffixing duplicate labels in result order."""
        reserved = set(keys)
        if len(reserved) != len(keys):
            unique_keys: list[str] = []
            next_suffix: dict[str, int] = {}
            for key in keys:
                if key not in next_suffix:
                    next_suffix[key] = 2
                    unique_keys.append(key)
                    continue

                suffix = next_suffix[key]
                label = f"{key}_{suffix}"
                while label in reserved:
                    suffix += 1
                    label = f"{key}_{suffix}"
                reserved.add(label)
                next_suffix[key] = suffix + 1
                unique_keys.append(label)
            keys = unique_keys
        return [dict(zip(keys, row, strict=False)) for row in rows]
