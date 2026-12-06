"""Warehouse cost guards: reject a query whose estimated scan is over the cap, before it runs.

The estimate comes from the connector (``BaseConnector.estimate_scan``: a
BigQuery dry run, or EXPLAIN on Snowflake, Databricks, Redshift and Trino).
A rejection is a ``CostLimitError`` whose message says what the query would
scan, what the cap is and which columns would narrow it, so the model can
repair the query like any other failure.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from querypilot.core.config import CostGuardSettings
from querypilot.core.types import QueryResult, ScanEstimate
from querypilot.core.units import TIB, format_bytes

logger = logging.getLogger("querypilot.cost")

# Warehouses billed by bytes scanned (on-demand), not by warehouse time.
BYTE_BILLED = frozenset({"bigquery"})
COST_LIMIT_PREFIX = "Query would "
_SELECT_FEWER = "Select only the columns you need: columnar warehouses read (and bill) per column."


class CostLimitError(RuntimeError):
    """A query the cost guard rejected before it ran; ``str(exc)`` is the feedback."""

    def __init__(self, message: str, *, estimate: ScanEstimate | None, hints: list[str] | None = None) -> None:
        super().__init__(message)
        self.estimate = estimate
        self.hints = list(hints or [])

    @property
    def feedback(self) -> list[str]:
        """The message and hints as repair feedback lines."""
        return [str(self), *(f"Hint: {hint}" for hint in self.hints)]


class CostEstimateError(CostLimitError):
    """A query refused because the warehouse could not estimate it (``on_estimate_error: deny``)."""

    def __init__(self, message: str, *, hints: list[str] | None = None) -> None:
        super().__init__(message, estimate=None, hints=hints)


def over_cap(estimate: ScanEstimate, settings: CostGuardSettings) -> bool:
    """True when ``estimate`` exceeds any cap in ``settings``."""
    return _violation(estimate, settings) is not None


def check_scan(estimate: ScanEstimate | None, settings: CostGuardSettings) -> CostLimitError | None:
    """The rejection for ``estimate``, or None when it is within every cap (or unknown)."""
    if estimate is None:
        return None
    violation = _violation(estimate, settings)
    if violation is None:
        return None
    hints = _narrowing_hints(estimate)
    return CostLimitError(f"{violation} {hints[0]}", estimate=estimate, hints=hints[1:])


def estimate_scan(
    connector: Any,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    role: str | None = None,
    on_error: str = "allow",
) -> ScanEstimate | None:
    """The connector's estimate for ``sql``, or None when the engine gives none.

    When the estimate itself fails (EXPLAIN or the dry run raises), ``on_error``
    decides: "deny" raises ``CostEstimateError`` so the query does not run
    unguarded; "allow" logs it and returns None.
    """
    estimator = getattr(connector, "estimate_scan", None)
    if estimator is None:
        return None
    try:
        estimate = estimator(sql, params, role=role)
    except Exception as exc:
        reason = _first_line(exc)
        if on_error == "deny":
            raise CostEstimateError(
                f"The warehouse could not estimate this query's scan, so the cost guard did not run it: {reason}",
                hints=[
                    "If the SQL is wrong, the same error would stop the query: fix it and try again.",
                    (
                        "If the estimate is failing for every query (e.g. no permission to EXPLAIN), set "
                        "cost_guard.on_estimate_error: allow to run queries the warehouse can't estimate."
                    ),
                ],
            ) from exc
        logger.warning("Could not estimate the query's scan: %s", reason)
        return None
    return estimate if isinstance(estimate, ScanEstimate) else None


def _first_line(exc: Exception) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    text = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return text[:300]


def attach_cost(
    result: QueryResult,
    settings: CostGuardSettings,
    *,
    engine: str | None,
    scan: ScanEstimate | None = None,
    processed: int | None = None,
    billed: int | None = None,
) -> QueryResult:
    """Fill ``result``'s bytes scanned and warehouse cost from the job's stats or the estimate."""
    result.scan = scan
    result.bytes_scanned = processed if processed is not None else (scan.bytes_scanned if scan else None)
    result.warehouse_cost_usd = warehouse_cost(
        settings,
        engine,
        bytes_billed=billed if billed is not None else result.bytes_scanned,
        execution_time_ms=result.execution_time_ms,
    )
    return result


def warehouse_cost(
    settings: CostGuardSettings,
    engine: str | None,
    *,
    bytes_billed: int | None,
    execution_time_ms: int | None,
) -> float | None:
    """Estimated USD for one query: bytes x price per TiB (BigQuery on-demand), or run time
    x credits per hour x price per credit (time-billed warehouses). None where unknown."""
    if engine in BYTE_BILLED:
        if bytes_billed is None:
            return None
        return round(bytes_billed / TIB * settings.price_per_tib, 6)
    if settings.credits_per_hour is None or settings.price_per_credit is None or execution_time_ms is None:
        return None
    return round(execution_time_ms / 3_600_000 * settings.credits_per_hour * settings.price_per_credit, 6)


def _violation(estimate: ScanEstimate, settings: CostGuardSettings) -> str | None:
    cap = settings.max_bytes_scanned
    if cap is not None and estimate.bytes_scanned is not None and estimate.bytes_scanned > cap:
        return f"{COST_LIMIT_PREFIX}scan {format_bytes(estimate.bytes_scanned)}; the cap is {format_bytes(cap)}."
    cap = settings.max_partitions_scanned
    if cap is not None and estimate.partitions_scanned is not None and estimate.partitions_scanned > cap:
        of = f" of {estimate.partitions_total:,}" if estimate.partitions_total else ""
        return (
            f"{COST_LIMIT_PREFIX}read {estimate.partitions_scanned:,}{of} micro-partitions; "
            f"the cap is {cap:,}."
        )
    limit = settings.max_explain_cost
    if limit is not None and estimate.explain_cost is not None and estimate.explain_cost > limit:
        return f"{COST_LIMIT_PREFIX}cost {estimate.explain_cost:,.0f} by the planner's estimate; the cap is {limit:,.0f}."
    return None


def _narrowing_hints(estimate: ScanEstimate) -> list[str]:
    """What would make the scan smaller: the first one ends the message, the rest are hints."""
    hints: list[str] = []
    for table, columns in estimate.partition_columns.items():
        if not columns:
            continue
        kind = "partition column" if estimate.engine != "snowflake" else "clustering key column"
        first, *rest = columns
        clustered = f" (then {', '.join(rest)})" if rest else ""
        hints.append(f"Filter on the {kind} {first} of {table}{clustered} to narrow it.")
    if not hints:
        largest = next((table for table in estimate.tables), None)
        target = f" on {largest}" if largest else ""
        hints.append(f"Add a selective filter{target} (a date range, for example) to narrow it.")
    if estimate.engine == "redshift":
        hints.append("Filter on the sort key and avoid cross joins and broadcast (DS_BCAST) joins.")
    else:
        hints.append(_SELECT_FEWER)
    hints.append("Aggregate in the query rather than returning detail rows.")
    return hints
