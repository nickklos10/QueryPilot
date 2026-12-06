from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from sys import getsizeof
from typing import TYPE_CHECKING, Any

from querypilot.core.limits import ResultSizeLimitError
from querypilot.core.types import DatabaseSchema, ScanEstimate

if TYPE_CHECKING:
    from querypilot.core.config import CostGuardSettings


class BaseConnector(ABC):
    # Set by QueryPilot from its config's ``cost_guard``: caps the warehouse enforces
    # itself (BigQuery ``maximum_bytes_billed``) and the Snowflake warehouse to use.
    cost_guard: CostGuardSettings | None = None

    def __init__(self, database_url: str, timeout_seconds: int = 10) -> None:
        self.database_url = database_url
        self.timeout_seconds = timeout_seconds

    @abstractmethod
    def get_schema(self) -> DatabaseSchema:
        raise NotImplementedError

    @abstractmethod
    def execute_readonly(
        self, sql: str, params: Mapping[str, Any] | None = None, *, role: str | None = None
    ) -> tuple[list[dict], int]:
        """Run ``sql`` read-only, with bind ``params`` (``:name`` in the SQL) and, where the
        database supports it, as ``role`` (Postgres ``SET LOCAL ROLE``)."""
        raise NotImplementedError

    def estimate_scan(
        self, sql: str, params: Mapping[str, Any] | None = None, *, role: str | None = None
    ) -> ScanEstimate | None:
        """What ``sql`` would scan, asked of the warehouse before it runs (dry run or EXPLAIN);
        None where the database gives no estimate."""
        return None

    def scanned_bytes(self) -> tuple[int | None, int | None]:
        """(bytes processed, bytes billed) by this thread's last query, where the warehouse
        reports them (BigQuery); (None, None) otherwise."""
        return None, None

    @staticmethod
    def rows_to_dicts(
        keys: Sequence[str], rows: Iterable[Sequence[object]], *, max_bytes: int | None = None
    ) -> list[dict]:
        """Keep every column by position, optionally bounding retained result memory."""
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
        if max_bytes is None:
            return [dict(zip(keys, row, strict=False)) for row in rows]

        collected: list[dict] = []
        remaining = _check_size(keys, max_bytes)
        for row in rows:
            mapped = dict(zip(keys, row, strict=False))
            remaining = _check_size(mapped, remaining)
            collected.append(mapped)
        return collected


def _check_size(value: object, remaining: int) -> int:
    """Count common DB values, including nested arrays, JSON and binary payloads."""
    stack = [iter((value,))]
    while stack:
        child = next(stack[-1], _END)
        if child is _END:
            stack.pop()
            continue
        remaining -= getsizeof(child)
        if isinstance(child, memoryview):
            remaining -= child.nbytes
        if remaining < 0:
            raise ResultSizeLimitError("SQL result is too large. Select fewer rows or columns.")
        if isinstance(child, dict):
            stack.extend((iter(child.values()), iter(child.keys())))
        elif isinstance(child, (list, tuple)):
            stack.append(iter(child))
    return remaining


_END = object()


def _bound(params: Mapping[str, Any] | None) -> tuple[dict[str, Any], ...]:
    """Extra ``Connection.execute`` arguments: the bind parameters, when there are any."""
    return (dict(params),) if params else ()


def connection_label(database_url: str | None) -> tuple[str | None, str | None]:
    """The engine and database named by a connection URL, for showing where a result came from.

    Nothing else from the URL: no host, user, password or options, which can
    carry tokens. A SQLite file is named by its file name.
    """
    if not database_url:
        return None, None
    from pathlib import PurePath

    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    try:
        url = make_url(str(database_url))
    except (ArgumentError, ValueError):
        return None, None
    engine = url.get_backend_name()
    database = url.database or None
    if engine in {"sqlite", "duckdb"} and database and database != ":memory:":
        database = PurePath(database).name
    elif engine == "databricks" and not database:
        catalog = url.query.get("catalog")
        database = catalog if isinstance(catalog, str) else None
    return engine, database
