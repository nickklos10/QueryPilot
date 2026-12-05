"""Read a warehouse's own scan estimate: BigQuery dry runs, and EXPLAIN on Snowflake,
Databricks, Redshift and Trino.

The parsers take what the warehouse returned (a dry-run job, EXPLAIN text or
JSON), so tests can feed them recorded responses.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from typing import Any

from querypilot.core.types import ScanEstimate

# EXPLAIN prefix per SQLAlchemy backend.
EXPLAIN_PREFIX = {
    "snowflake": "EXPLAIN USING JSON ",
    "databricks": "EXPLAIN COST ",
    "redshift": "EXPLAIN ",
    "trino": "EXPLAIN (TYPE IO, FORMAT JSON) ",
}
# How many tables to look up partition columns for (one metadata call each).
MAX_PARTITION_LOOKUPS = 5

_SPARK_UNITS = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40, "PiB": 2**50, "EiB": 2**60}
_SPARK_SIZE = re.compile(r"sizeInBytes=([0-9.Ee+]+)\s*(B|KiB|MiB|GiB|TiB|PiB|EiB)?")
# Spark reports Long.MaxValue (8.0 EiB) for a table without statistics.
_SPARK_UNKNOWN = 2**63 - 2**53
_RELATION = re.compile(r"\b(?:Relation|HiveTableRelation)\s+\[?([\w.`]+)")
_REDSHIFT_COST = re.compile(r"cost=([0-9.]+)\.\.([0-9.]+)")
_REDSHIFT_SCAN = re.compile(r"Scan(?: \w+)* on ([\w.\"]+)")
_CLUSTER_KEY = re.compile(r"\((.*)\)", re.DOTALL)


# --------------------------------------------------------------------------- BigQuery


def bigquery_estimate(job: Any) -> ScanEstimate:
    """The estimate from a dry-run ``QueryJob``: bytes it would process and the tables it reads."""
    processed = getattr(job, "total_bytes_processed", None)
    tables = {_bigquery_name(ref): None for ref in getattr(job, "referenced_tables", None) or []}
    return ScanEstimate(engine="bigquery", bytes_scanned=int(processed) if processed is not None else None, tables=tables)


def bigquery_partition_columns(client: Any, job: Any) -> dict[str, list[str]]:
    """Partitioning then clustering columns of the tables a dry-run job reads."""
    found: dict[str, list[str]] = {}
    for ref in list(getattr(job, "referenced_tables", None) or [])[:MAX_PARTITION_LOOKUPS]:
        table = client.get_table(ref)
        columns: list[str] = []
        time_partitioning = getattr(table, "time_partitioning", None)
        if time_partitioning is not None:
            # Ingestion-time partitioning has no field: filter on the pseudo-column.
            columns.append(getattr(time_partitioning, "field", None) or "_PARTITIONTIME")
        range_partitioning = getattr(table, "range_partitioning", None)
        if range_partitioning is not None and getattr(range_partitioning, "field", None):
            columns.append(range_partitioning.field)
        columns.extend(c for c in getattr(table, "clustering_fields", None) or [] if c not in columns)
        if columns:
            found[_bigquery_name(ref)] = columns
    return found


def _bigquery_name(ref: Any) -> str:
    dataset = getattr(ref, "dataset_id", None)
    table = getattr(ref, "table_id", None) or str(ref)
    return f"{dataset}.{table}" if dataset else table


# --------------------------------------------------------------------------- Snowflake


def snowflake_estimate(content: str | dict) -> ScanEstimate:
    """From ``EXPLAIN USING JSON``: partitions and bytes assigned, overall and per table."""
    plan = json.loads(content) if isinstance(content, str) else content
    stats = plan.get("GlobalStats") or {}
    tables: dict[str, int | None] = {}
    for step in plan.get("Operations") or []:
        for operation in step if isinstance(step, list) else [step]:
            if operation.get("operation") != "TableScan":
                continue
            for name in operation.get("objects") or []:
                partitions = operation.get("partitionsAssigned")
                tables[name] = (tables.get(name) or 0) + int(partitions or 0)
    return ScanEstimate(
        engine="snowflake",
        bytes_scanned=_int(stats.get("bytesAssigned")),
        partitions_scanned=_int(stats.get("partitionsAssigned")),
        partitions_total=_int(stats.get("partitionsTotal")),
        tables=dict(sorted(tables.items(), key=lambda item: -(item[1] or 0))),
    )


def snowflake_clustering_columns(clustering_key: str | None) -> list[str]:
    """``LINEAR(event_date, region)`` -> ["event_date", "region"]."""
    if not clustering_key:
        return []
    match = _CLUSTER_KEY.search(clustering_key)
    inner = match.group(1) if match else clustering_key
    return [part.strip().strip('"') for part in inner.split(",") if part.strip()]


# --------------------------------------------------------------------------- Databricks


def databricks_estimate(plan: str) -> ScanEstimate:
    """From ``EXPLAIN COST``: the sizes Spark's optimizer gives the relations the query reads.

    The leaf ``Relation`` nodes of the optimized logical plan are the scans;
    a table without statistics (reported as 8 EiB) makes the estimate unknown.
    """
    section = plan
    start = plan.find("== Optimized Logical Plan ==")
    if start != -1:
        end = plan.find("== Physical Plan ==", start)
        section = plan[start : end if end != -1 else None]
    tables: dict[str, int | None] = {}
    unknown = False
    for line in section.splitlines():
        relation = _RELATION.search(line)
        size = _SPARK_SIZE.search(line)
        if relation is None or size is None:
            continue
        value = parse_spark_size(size.group(1), size.group(2))
        name = relation.group(1).strip("`")
        if value is None:
            unknown = True
            tables[name] = None
            continue
        tables[name] = (tables.get(name) or 0) + value
    total = None if unknown or not tables else sum(v for v in tables.values() if v is not None)
    return ScanEstimate(engine="databricks", bytes_scanned=total, tables=_largest_first(tables))


def parse_spark_size(number: str, unit: str | None) -> int | None:
    """``48.0`` ``GiB`` -> bytes; None for Spark's "no statistics" value."""
    try:
        value = float(number) * _SPARK_UNITS.get(unit or "B", 1)
    except ValueError:
        return None
    if math.isnan(value) or value >= _SPARK_UNKNOWN:
        return None
    return int(value)


# --------------------------------------------------------------------------- Redshift


def redshift_estimate(lines: Iterable[str]) -> ScanEstimate:
    """From ``EXPLAIN``: the top node's total cost, and each scan's cost by table."""
    top: float | None = None
    tables: dict[str, int | None] = {}
    for line in lines:
        cost = _REDSHIFT_COST.search(line)
        if cost is None:
            continue
        total = float(cost.group(2))
        if top is None:
            top = total
        scan = _REDSHIFT_SCAN.search(line)
        if scan is not None:
            name = scan.group(1).strip('"')
            tables[name] = max(tables.get(name) or 0, int(total))
    return ScanEstimate(engine="redshift", explain_cost=top, tables=_largest_first(tables))


# --------------------------------------------------------------------------- Trino


def trino_estimate(content: str | dict) -> ScanEstimate:
    """From ``EXPLAIN (TYPE IO, FORMAT JSON)``: the estimated bytes read from each input table."""
    plan = json.loads(content) if isinstance(content, str) else content
    tables: dict[str, int | None] = {}
    unknown = False
    for entry in plan.get("inputTableColumnInfos") or []:
        table = entry.get("table") or {}
        schema_table = table.get("schemaTable") or {}
        name = ".".join(
            part for part in (table.get("catalog"), schema_table.get("schema"), schema_table.get("table")) if part
        )
        size = _float((entry.get("estimate") or {}).get("outputSizeInBytes"))
        if size is None:
            unknown = True
            tables[name] = None
        else:
            tables[name] = (tables.get(name) or 0) + int(size)
    total = None if unknown or not tables else sum(v for v in tables.values() if v is not None)
    return ScanEstimate(engine="trino", bytes_scanned=total, tables=_largest_first(tables))


# --------------------------------------------------------------------------- helpers


def _largest_first(tables: dict[str, int | None]) -> dict[str, int | None]:
    return dict(sorted(tables.items(), key=lambda item: -(item[1] or 0)))


def _int(value: Any) -> int | None:
    number = _float(value)
    return int(number) if number is not None else None


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) or math.isinf(number) else number
