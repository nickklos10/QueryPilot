from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from querypilot.connectors.base import BaseConnector
from querypilot.core.types import QueryResult


def execute(
    connector: BaseConnector,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    role: str | None = None,
) -> QueryResult:
    start = time.perf_counter()
    if params or role:
        rows, row_count = connector.execute_readonly(sql, params, role=role)
    else:
        # Connectors written before bind parameters take the SQL alone.
        rows, row_count = connector.execute_readonly(sql)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return QueryResult(sql=sql, rows=rows, row_count=row_count, execution_time_ms=elapsed_ms)
