"""Connector for any database with a SQLAlchemy dialect."""
from __future__ import annotations

import copy
import logging
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Connection, Engine, make_url
from sqlalchemy.exc import NoSuchModuleError

from querypilot.connectors import cost as scan_cost
from querypilot.connectors.base import BaseConnector, _bound
from querypilot.core.limits import MAX_RESULT_BYTES
from querypilot.core.types import DatabaseSchema, ScanEstimate

logger = logging.getLogger("querypilot.connectors")

# URL backend -> the querypilot extra that installs its driver.
DRIVER_EXTRAS = {
    "bigquery": "bigquery",
    "databricks": "databricks",
    "duckdb": "duckdb",
    "mariadb": "mysql",
    "mssql": "mssql",
    "mysql": "mysql",
    "oracle": "oracle",
    "redshift": "redshift",
    "snowflake": "snowflake",
    "trino": "trino",
}

# Driver used when the URL names none, matching the driver each extra installs.
_DEFAULT_DRIVERS = {"mariadb": "pymysql", "mysql": "pymysql", "oracle": "oracledb"}


class SQLAlchemyConnector(BaseConnector):
    """Read-only connector for any SQLAlchemy-supported database.

    Every query runs in a transaction that is always rolled back. Where the engine has
    them, native guards are added on top:

    - DuckDB: file databases open with ``read_only=True``; queries are interrupted at the timeout.
    - MySQL / MariaDB: ``START TRANSACTION READ ONLY`` plus a per-session statement timeout.
    - Oracle: ``SET TRANSACTION READ ONLY``.
    - Snowflake: ``STATEMENT_TIMEOUT_IN_SECONDS``, and ``USE WAREHOUSE`` when ``cost_guard``
      names one; Redshift: ``statement_timeout``.
    - BigQuery: with a ``cost_guard`` byte cap, every job carries ``maximum_bytes_billed``.
    - SQLite (when given an Engine): ``PRAGMA query_only`` for the duration of the query
      (then restored to its previous value) and a progress-handler deadline at the timeout.

    Other engines (SQL Server, BigQuery, Trino, Databricks, ...) rely on rollback alone,
    which does not undo non-transactional side effects. Connect with a database role
    that can only read; that is the real guarantee, and the validator is a second line.
    """

    def __init__(
        self,
        database_url: str | URL | Engine,
        timeout_seconds: int = 10,
        *,
        schemas: list[str] | None = None,
        engine_kwargs: dict[str, Any] | None = None,
        dialect: str | None = None,
    ) -> None:
        if isinstance(database_url, Engine):
            self.engine = database_url
        else:
            self.engine = build_engine(database_url, engine_kwargs)
        super().__init__(_display_url(database_url, self.engine), timeout_seconds)
        self.schemas = schemas
        self.backend = self.engine.dialect.name
        self.dialect = dialect or _sqlglot_dialect(self.engine)

    def get_schema(self) -> DatabaseSchema:
        from querypilot.schema.introspector import introspect_engine

        return introspect_engine(self.engine, self.dialect, self.schemas)

    def execute_readonly(
        self, sql: str, params: Mapping[str, Any] | None = None, *, role: str | None = None
    ) -> tuple[list[dict], int]:
        self._scan.value = (None, None)
        with self._session(role) as conn:
            self._cap_bigquery_job(conn)
            with self._timeout(conn):
                statement = text(sql)
                if conn.dialect.supports_server_side_cursors:
                    statement = statement.execution_options(yield_per=1)
                with conn.execute(statement, *_bound(params)) as result:
                    # Read before fetching: the cursor forgets its job once the rows are consumed.
                    scan = _bigquery_job_bytes(conn, result) if self.backend == "bigquery" else None
                    rows = self.rows_to_dicts(list(result.keys()), result, max_bytes=MAX_RESULT_BYTES)
                    if scan is not None:
                        self._scan.value = scan
        return rows, len(rows)

    def estimate_scan(
        self, sql: str, params: Mapping[str, Any] | None = None, *, role: str | None = None
    ) -> ScanEstimate | None:
        """A BigQuery dry run, or EXPLAIN on Snowflake, Databricks, Redshift and Trino.

        When the estimate is over a ``cost_guard`` cap, the partitioning and
        clustering columns of the tables read are looked up for the feedback.
        """
        if self.backend != "bigquery" and self.backend not in scan_cost.EXPLAIN_PREFIX:
            return None
        with self._session(role) as conn:
            if self.backend == "bigquery":
                return self._bigquery_dry_run(conn, sql, params)
            prefix = scan_cost.EXPLAIN_PREFIX[self.backend]
            rows = [tuple(row) for row in conn.execute(text(prefix + sql), *_bound(params))]
            if self.backend == "redshift":
                return scan_cost.redshift_estimate(str(row[0]) for row in rows)
            if self.backend == "databricks":
                return scan_cost.databricks_estimate("\n".join(str(row[0]) for row in rows))
            content = rows[0][0] if rows else "{}"
            if self.backend == "trino":
                return scan_cost.trino_estimate(content)
            estimate = scan_cost.snowflake_estimate(content)
            if self._over_cap(estimate):
                estimate.partition_columns = _snowflake_clustering(conn, estimate)
            return estimate

    def scanned_bytes(self) -> tuple[int | None, int | None]:
        return getattr(self._scan, "value", None) or (None, None)

    @property
    def _scan(self) -> threading.local:
        # Per thread: one connector serves concurrent requests.
        local = self.__dict__.get("_scan_local")
        if local is None:
            local = self.__dict__.setdefault("_scan_local", threading.local())
        return local

    @contextmanager
    def _session(self, role: str | None) -> Iterator[Connection]:
        """A connection in a transaction that is always rolled back, with the session's guards set."""
        if role and self.backend not in {"postgresql", "redshift"}:
            raise ValueError(
                f"db_role applies to Postgres only, not {self.backend}; give the identity "
                "its own database_url (e.g. with an OAuth token) instead."
            )
        with self.engine.connect() as conn:
            transaction = conn.begin()
            resets: list[str] = []
            try:
                resets = self._reset_statements(conn)
                for statement in self._session_statements(conn):
                    conn.execute(text(statement))
                if role:
                    conn.execute(text(f"SET LOCAL ROLE {conn.dialect.identifier_preparer.quote_identifier(role)}"))
                yield conn
            finally:
                try:
                    transaction.rollback()
                finally:
                    # Session settings are restored even when the rollback fails.
                    for statement in resets:
                        conn.execute(text(statement))
                        conn.rollback()

    def _over_cap(self, estimate: ScanEstimate) -> bool:
        from querypilot.execution.cost import over_cap

        return self.cost_guard is not None and over_cap(estimate, self.cost_guard)

    def _bigquery_dry_run(self, conn: Connection, sql: str, params: Mapping[str, Any] | None) -> ScanEstimate:
        """Ask BigQuery what the query would process, without running (or billing) it.

        A dry-run job (jobs.insert), not the DB-API cursor: the cursor sends dry
        runs through jobs.query, whose answer has no job to read the referenced
        tables from, and its ``query_job`` is None for them.
        """
        from google.cloud.bigquery import QueryJobConfig

        client = _bigquery_client(conn)
        if client is None:
            return ScanEstimate(engine="bigquery")
        if params:
            # The bytes a query reads don't depend on how its values are bound.
            sql = str(
                text(sql).bindparams(**params).compile(dialect=conn.dialect, compile_kwargs={"literal_binds": True})
            )
        job = client.query(sql, job_config=QueryJobConfig(dry_run=True, use_query_cache=False))
        estimate = scan_cost.bigquery_estimate(job)
        if self._over_cap(estimate):
            try:
                estimate.partition_columns = scan_cost.bigquery_partition_columns(client, job)
            except Exception as exc:  # noqa: BLE001 - the feedback is still useful without them
                logger.debug("Could not look up partition columns: %s", exc)
        return estimate

    def _cap_bigquery_job(self, conn: Connection) -> None:
        """Put the byte cap on the job, so BigQuery itself refuses to bill past it."""
        cap = self.cost_guard.max_bytes_scanned if self.cost_guard is not None else None
        if self.backend != "bigquery" or cap is None:
            return
        client = _bigquery_client(conn)
        if client is None:
            return
        from google.cloud.bigquery import QueryJobConfig

        current = getattr(client, "default_query_job_config", None)
        config = copy.copy(current) if current is not None else QueryJobConfig()
        existing = config.maximum_bytes_billed
        # A tighter cap already on the connection (e.g. the URL's) stays.
        config.maximum_bytes_billed = min(int(existing), cap) if existing else cap
        client.default_query_job_config = config

    def _session_statements(self, conn: Connection | None = None) -> list[str]:
        seconds = self.timeout_seconds
        if self.backend in {"mysql", "mariadb"} and _is_mariadb(conn, self.backend):
            # MariaDB rejects MAX_EXECUTION_TIME, also when reached via a mysql:// URL.
            return [f"SET SESSION max_statement_time = {seconds}", "START TRANSACTION READ ONLY"]
        if self.backend == "mysql":
            return [
                f"SET SESSION MAX_EXECUTION_TIME = {seconds * 1000}",
                "START TRANSACTION READ ONLY",
            ]
        if self.backend == "oracle":
            return ["SET TRANSACTION READ ONLY"]
        if self.backend == "snowflake":
            statements = [f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {seconds}"]
            warehouse = self.cost_guard.warehouse if self.cost_guard is not None else None
            if warehouse:
                # Validated as a plain identifier (CostGuardSettings), so safe unquoted.
                statements.append(f"USE WAREHOUSE {warehouse}")
            return statements
        if self.backend == "redshift":
            return [f"SET statement_timeout TO {seconds * 1000}"]
        if self.backend == "sqlite":
            return ["PRAGMA query_only = ON"]
        return []

    def _reset_statements(self, conn: Connection) -> list[str]:
        """Statements that restore the session settings changed for the query."""
        if self.backend == "sqlite":
            previous = conn.execute(text("PRAGMA query_only")).scalar()
            return [f"PRAGMA query_only = {1 if previous else 0}"]
        return []

    @contextmanager
    def _timeout(self, conn: Connection):
        """Stop the query at the timeout on drivers that support it (DuckDB, SQLite)."""
        dbapi_connection = conn.connection.dbapi_connection
        if self.backend == "sqlite":
            set_handler = getattr(dbapi_connection, "set_progress_handler", None)
            if set_handler is not None:
                set_handler(_deadline_handler(self.timeout_seconds), 1000)
                try:
                    yield
                finally:
                    set_handler(None, 1000)
                return
        interrupt = None
        if self.backend == "duckdb":
            interrupt = getattr(dbapi_connection, "interrupt", None)
        if interrupt is None:
            yield
            return
        timer = threading.Timer(self.timeout_seconds, interrupt)
        timer.start()
        try:
            yield
        finally:
            timer.cancel()


def _bigquery_client(conn: Connection) -> Any:
    """The ``google.cloud.bigquery.Client`` behind a sqlalchemy-bigquery connection.

    The DB-API connection keeps it as ``_client`` (no public accessor);
    tests/test_drivers_contract.py fails if a driver release moves it.
    """
    return getattr(conn.connection.dbapi_connection, "_client", None)


def _bigquery_job_bytes(conn: Connection, result: Any) -> tuple[int | None, int | None]:
    """(bytes processed, bytes billed) of the query a BigQuery DB-API cursor just ran.

    Processed comes with the rows (``RowIterator.total_bytes_processed``); billed
    needs the job's statistics (one free jobs.get call).
    """
    rows = getattr(getattr(result, "cursor", None), "_query_rows", None)
    processed = _int_or_none(getattr(rows, "total_bytes_processed", None))
    billed = None
    job_id = getattr(rows, "job_id", None)
    client = _bigquery_client(conn)
    if job_id and client is not None:
        try:
            job = client.get_job(job_id, project=getattr(rows, "project", None), location=getattr(rows, "location", None))
            billed = _int_or_none(getattr(job, "total_bytes_billed", None))
            processed = processed if processed is not None else _int_or_none(getattr(job, "total_bytes_processed", None))
        except Exception as exc:  # noqa: BLE001 - the answer stands without the billing figure
            logger.debug("Could not read the BigQuery job's statistics: %s", exc)
    return processed, billed


def _int_or_none(value: Any) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _snowflake_clustering(conn: Connection, estimate: ScanEstimate) -> dict[str, list[str]]:
    """Clustering key columns of the tables a Snowflake plan scans (best effort)."""
    found: dict[str, list[str]] = {}
    for name in list(estimate.tables)[: scan_cost.MAX_PARTITION_LOOKUPS]:
        parts = name.split(".")
        if len(parts) != 3:
            continue
        database, schema, table = parts
        if not all(part.replace("_", "").replace("$", "").isalnum() for part in parts):
            continue
        try:
            key = conn.execute(
                text(
                    f"SELECT clustering_key FROM {database}.information_schema.tables "
                    "WHERE table_schema = :schema AND table_name = :table"
                ),
                {"schema": schema, "table": table},
            ).scalar()
        except Exception as exc:  # noqa: BLE001 - the feedback is still useful without them
            logger.debug("Could not look up the clustering key of %s: %s", name, exc)
            continue
        columns = scan_cost.snowflake_clustering_columns(key)
        if columns:
            found[name] = columns
    return found


def _is_mariadb(conn: Connection | None, backend: str) -> bool:
    """MariaDB is detected on the connection: a mysql+pymysql:// URL can reach either server."""
    if backend == "mariadb":
        return True
    dialect = getattr(conn, "dialect", None)
    return bool(getattr(dialect, "is_mariadb", False))


def _deadline_handler(timeout_seconds: int):
    """SQLite progress handler that aborts the statement once the timeout has passed."""
    deadline = time.monotonic() + timeout_seconds

    def handler() -> int:
        return 1 if time.monotonic() > deadline else 0

    return handler


def build_engine(database_url: str | URL, engine_kwargs: dict[str, Any] | None = None) -> Engine:
    """Create an engine, defaulting the driver and DuckDB read-only mode, with a clear
    ImportError naming the pip extra when the driver is missing."""
    url = with_default_driver(make_url(database_url))
    kwargs: dict[str, Any] = {"pool_pre_ping": True, **(engine_kwargs or {})}
    if url.get_backend_name() == "duckdb" and _is_duckdb_file(url):
        kwargs["connect_args"] = {"read_only": True, **kwargs.get("connect_args", {})}
    try:
        return create_engine(url, **kwargs)
    except (NoSuchModuleError, ImportError) as exc:
        raise missing_driver_error(url.get_backend_name()) from exc


def with_default_driver(url: URL) -> URL:
    backend = url.get_backend_name()
    if "+" not in url.drivername and backend in _DEFAULT_DRIVERS:
        return url.set(drivername=f"{backend}+{_DEFAULT_DRIVERS[backend]}")
    return url


def missing_driver_error(backend: str) -> ImportError:
    extra = DRIVER_EXTRAS.get(backend)
    if extra is None:
        return ImportError(
            f"No SQLAlchemy driver is installed for '{backend}' URLs. "
            "Install the dialect package for your database."
        )
    return ImportError(
        f"The driver for '{backend}' URLs is not installed. "
        f'Install it with: pip install "querypilot[{extra}]"'
    )


def _is_duckdb_file(url: URL) -> bool:
    database = url.database or ""
    return bool(database) and database != ":memory:" and not database.startswith(("md:", "motherduck:"))


def _display_url(database_url: str | URL | Engine, engine: Engine) -> str:
    if isinstance(database_url, str):
        return database_url
    return engine.url.render_as_string(hide_password=True)


def _sqlglot_dialect(engine: Engine) -> str:
    from querypilot.connectors.registry import dialect_from_url

    try:
        return dialect_from_url(engine.url)
    except ValueError:
        return engine.dialect.name
