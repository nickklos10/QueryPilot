"""Tell a SQL error from an upstream failure, for every connector.

The repair loop and agent tools used to treat every exception from the
database the same way: as a mistake in the SQL. A dropped connection, an
unreachable host or a throttled warehouse is not one. Sending it back to the
model wastes attempts and invites it to "fix" SQL that was fine. Each failure
now has a kind:

- ``database``: the database rejected the SQL (unknown column, type mismatch,
  syntax). The model can repair it.
- ``timeout``: the query ran past the statement timeout. Narrowing it may help.
- ``upstream``: the connection, network, authentication or the warehouse
  service failed. Not the SQL's fault; retrying later may work.

Drivers disagree on exception classes (SQLite raises ``OperationalError`` for
an unknown column; Postgres raises it for a dropped connection), so the class
decides first and the message breaks ties. See
docs/research/hardening-2026-12.md (R8).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

DATABASE = "database"
TIMEOUT = "timeout"
UPSTREAM = "upstream"


class UpstreamError(ValueError):
    """A query that failed outside the SQL (connection, network, warehouse service).

    A ``ValueError`` like every other ``ask`` failure, so existing callers keep
    working; catch this first to tell it apart.
    """

    kind = UPSTREAM
    retryable = True


@dataclass(frozen=True)
class ErrorKind:
    kind: str
    retryable: bool


_TIMEOUT = re.compile(
    r"statement timeout|canceling statement|query (?:was )?cancel+ed|timed? ?out|timeout expired|"
    r"deadline exceeded|max_execution_time|exceeded the maximum execution time|querycanceled",
    re.IGNORECASE,
)
_UPSTREAM = re.compile(
    r"could not connect|connection (?:refused|reset|timed out|closed|lost|aborted)|"
    r"server closed the connection|terminating connection|lost connection|"
    r"could not translate host|name or service not known|nodename nor servname|no route to host|"
    r"network is unreachable|broken pipe|ssl (?:syscall|error)|too many connections|"
    r"remaining connection slots|the database system is (?:starting up|shutting down|in recovery)|"
    r"service unavailable|internal server error|bad gateway|gateway timeout|"
    r"ratelimitexceeded|rate limit exceeded|backenderror|quota exceeded|too many requests|"
    r"warehouse .* (?:is )?(?:suspended|starting)",
    re.IGNORECASE,
)
# Credentials: upstream, but retrying won't help.
_AUTH = re.compile(
    r"authentication failed|password authentication|invalid (?:access )?token|token (?:has )?expired|"
    r"invalid credentials|unauthenticated",
    re.IGNORECASE,
)
# Driver and client-library classes that are about the connection, never the SQL.
_UPSTREAM_CLASSES = {
    "InterfaceError",
    "DisconnectionError",
    "ConnectionError",
    "ConnectionRefusedError",
    "ConnectionResetError",
    "ConnectionAbortedError",
    "BrokenPipeError",
    "ServiceUnavailable",
    "InternalServerError",
    "BadGateway",
    "TooManyRequests",
    "Unauthenticated",
    "RetryError",
}
_TIMEOUT_CLASSES = {"TimeoutError", "QueryCanceled", "GatewayTimeout", "DeadlineExceeded"}
# Classes that mean the SQL itself was rejected.
_SQL_CLASSES = {"ProgrammingError", "DataError", "IntegrityError", "NotSupportedError", "BadRequest"}


def classify_error(exc: BaseException) -> ErrorKind:
    """The kind of a failure raised while running a query."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    original = getattr(exc, "orig", None)  # SQLAlchemy wraps the driver's exception
    if original is not None:
        names |= {cls.__name__ for cls in type(original).__mro__}
    message = f"{exc} {original or ''}"

    if getattr(exc, "connection_invalidated", False):
        return ErrorKind(UPSTREAM, True)
    if _AUTH.search(message):
        return ErrorKind(UPSTREAM, False)
    if names & _TIMEOUT_CLASSES or (names & {"OperationalError"} and _TIMEOUT.search(message)):
        return ErrorKind(TIMEOUT, False)
    if names & _UPSTREAM_CLASSES:
        return ErrorKind(UPSTREAM, True)
    # BigQuery reports throttling and backend errors as HTTP 400 (BadRequest).
    if _UPSTREAM.search(message) and not (names & _SQL_CLASSES - {"BadRequest"}):
        return ErrorKind(UPSTREAM, True)
    if _TIMEOUT.search(message):
        return ErrorKind(TIMEOUT, False)
    if names & {"OSError"} and not names & {"FileNotFoundError", "PermissionError"}:
        return ErrorKind(UPSTREAM, True)
    return ErrorKind(DATABASE, False)
