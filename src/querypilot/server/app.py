from __future__ import annotations

from collections.abc import Callable
from hmac import compare_digest
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.engine import make_url
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from querypilot import QueryPilot
from querypilot.access import AccessPolicy
from querypilot.adapters.toolkit import public_sql
from querypilot.audit import AuditMetadata, InMemoryAuditSink
from querypilot.connectors.sqlite import sqlite_database_path
from querypilot.core.client import SQLValidationError
from querypilot.core.config import SafetyPolicy
from querypilot.core.limits import (
    MAX_QUESTION_BYTES,
    MAX_SQL_BYTES,
    GenerationBusyError,
    InputSizeLimitError,
    ResultSizeLimitError,
    require_size,
)
from querypilot.core.types import ValidationResult
from querypilot.evals.pipeline import run_case
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite
from querypilot.execution.errors import TIMEOUT, UPSTREAM, UpstreamError, classify_error
from querypilot.validation.feedback import clean_error, public_errors

_UPSTREAM_DETAIL = "The database is unreachable or failed upstream; the SQL was not the problem."

_bearer = HTTPBearer(auto_error=False)
_Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


class QuestionRequest(BaseModel):
    question: str = Field(max_length=MAX_QUESTION_BYTES)
    metadata: AuditMetadata | None = None


class SQLRequest(BaseModel):
    sql: str = Field(max_length=MAX_SQL_BYTES)
    metadata: AuditMetadata | None = None


class SchemaSearchRequest(BaseModel):
    query: str = Field(max_length=MAX_QUESTION_BYTES)
    metadata: AuditMetadata | None = None


class EvalRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


def create_app(
    querypilot: QueryPilot | None = None,
    *,
    database_url: str | None = None,
    dialect: str | None = None,
    readonly: bool = True,
    max_rows: int = 100,
    timeout_seconds: int = 10,
    max_generation_attempts: int = 3,
    allowed_tables: list[str] | None = None,
    blocked_tables: list[str] | None = None,
    safety_policy: SafetyPolicy | None = None,
    access_policy: AccessPolicy | None = None,
    api_token: str | None = None,
    admin_token: str | None = None,
    eval_suite: BenchmarkSuite | None = None,
) -> FastAPI:
    if admin_token and api_token == admin_token:
        raise ValueError("Use distinct API and administrator tokens.")
    if eval_suite is not None and not admin_token:
        raise ValueError("A server eval suite requires an administrator token.")
    qp = querypilot or _connect_querypilot(
        database_url=database_url,
        dialect=dialect,
        readonly=readonly,
        max_rows=max_rows,
        timeout_seconds=timeout_seconds,
        max_generation_attempts=max_generation_attempts,
        allowed_tables=allowed_tables,
        blocked_tables=blocked_tables,
        safety_policy=safety_policy,
        access_policy=access_policy,
    )

    app = FastAPI(
        title="QueryPilot",
        description="Safe SQL tool layer for AI agents.",
        version=_package_version(),
    )
    app.add_middleware(_RequestBodyLimit)
    app.state.querypilot = qp

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": [
                {key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()
            ]},
        )

    @app.exception_handler(InputSizeLimitError)
    async def input_too_large(_request: Request, exc: InputSizeLimitError) -> JSONResponse:
        return JSONResponse(status_code=413, content={"detail": str(exc)})

    @app.exception_handler(GenerationBusyError)
    async def generation_busy(_request: Request, exc: GenerationBusyError) -> JSONResponse:
        return JSONResponse(status_code=429, content={"detail": str(exc)})

    @app.exception_handler(ResultSizeLimitError)
    async def result_too_large(_request: Request, exc: ResultSizeLimitError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    as_caller = Depends(_caller_dependency(qp, api_token))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/schema")
    def get_schema(caller_qp: QueryPilot = as_caller) -> dict[str, Any]:
        # The policy-visible schema: blocked tables and hidden columns are left out.
        return caller_qp.visible_schema().model_dump()

    @app.post("/search-schema")
    def search_schema(request: SchemaSearchRequest, caller_qp: QueryPilot = as_caller) -> list[dict[str, Any]]:
        scoped_qp = caller_qp.with_audit_metadata(request.metadata)
        return [match.model_dump() for match in scoped_qp.search_schema(request.query)]

    @app.post("/ask")
    def ask(request: QuestionRequest, caller_qp: QueryPilot = as_caller) -> dict[str, Any]:
        scoped_qp = caller_qp.with_audit_metadata(request.metadata)
        try:
            answer = scoped_qp.ask(request.question)
        except (GenerationBusyError, InputSizeLimitError, ResultSizeLimitError):
            raise
        except UpstreamError as exc:
            raise HTTPException(status_code=503, detail=_UPSTREAM_DETAIL) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Could not answer the database question.") from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail="Could not answer the database question.") from exc
        generated_sql = answer.generated_sql or answer.sql
        sql, note = public_sql(generated_sql, answer.sql, answer.access_policy)
        return {
            "audit_id": answer.audit_id,
            "question": answer.question,
            "sql": sql,
            "generated_sql": answer.generated_sql,
            "rows": answer.rows,
            "truncated": answer.truncated,
            "source": answer.source.model_dump(mode="json") if answer.source else None,
            "explanation": answer.explanation,
            "validation": _public_validation(generated_sql, answer.validation),
            "execution_time_ms": answer.execution_time_ms,
            "tier": answer.tier,
            "escalated": answer.escalated,
            "verified": answer.verified_id is not None,
            "metric": answer.metric,
            "vote": answer.vote.model_dump() if answer.vote is not None else None,
            "bytes_scanned": answer.bytes_scanned,
            "warehouse_cost_usd": answer.warehouse_cost_usd,
            "note": note,
            "data_is_untrusted": True,
        }

    @app.post("/generate-sql")
    def generate_sql(request: QuestionRequest, caller_qp: QueryPilot = as_caller) -> dict[str, Any]:
        scoped_qp = caller_qp.with_audit_metadata(request.metadata)
        try:
            generated = scoped_qp.generate_sql(request.question)
        except (GenerationBusyError, InputSizeLimitError):
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail="Could not generate SQL.") from exc
        if generated.sql is None:
            errors = ["Could not generate SQL."]
        else:
            validation = scoped_qp.validator.validate(generated.sql, scoped_qp.get_schema())
            errors = public_errors(validation.errors) if not validation.valid else []
        return {
            "question": request.question,
            "sql": generated.sql if not errors else None,
            "explanation": generated.explanation if not errors else None,
            "errors": errors,
        }

    @app.post("/validate-sql")
    def validate_sql(request: SQLRequest, caller_qp: QueryPilot = as_caller) -> dict[str, Any]:
        scoped_qp = caller_qp.with_audit_metadata(request.metadata)
        require_size(request.sql, MAX_SQL_BYTES, "SQL")
        return _public_validation(request.sql, scoped_qp.validate_sql(request.sql))

    @app.post("/execute-sql")
    def execute_sql(request: SQLRequest, caller_qp: QueryPilot = as_caller) -> dict[str, Any]:
        scoped_qp = caller_qp.with_audit_metadata(request.metadata)
        require_size(request.sql, MAX_SQL_BYTES, "SQL")
        try:
            result = scoped_qp.execute_sql(request.sql)
        except SQLValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ResultSizeLimitError:
            raise
        except Exception as exc:
            kind = classify_error(exc).kind
            if kind == UPSTREAM:
                raise HTTPException(status_code=503, detail=_UPSTREAM_DETAIL) from exc
            if kind == TIMEOUT:
                raise HTTPException(status_code=400, detail="SQL execution timed out.") from exc
            raise HTTPException(status_code=400, detail="SQL execution failed.") from exc
        sql, note = public_sql(request.sql, result.sql, result.access_policy)
        return {
            "audit_id": result.audit_id,
            "sql": sql,
            "rows": result.rows,
            "row_count": result.row_count,
            "truncated": result.truncated,
            "source": result.source.model_dump(mode="json") if result.source else None,
            "execution_time_ms": result.execution_time_ms,
            "note": note,
            "data_is_untrusted": True,
        }

    if admin_token:
        admin_access = [Depends(_require_token(admin_token))]

        @app.get("/audit/recent", dependencies=admin_access)
        def recent_audit(limit: Annotated[int, Query(ge=1, le=1000)] = 100) -> list[dict[str, Any]]:
            return [record.model_dump() for record in qp.get_audit_records(limit)]

        if eval_suite is not None:
            cases = _prepare_eval_fixtures(eval_suite, qp)
            comparison = eval_suite.comparison.model_copy(deep=True)

            @app.post("/evals/run", dependencies=admin_access)
            def run_evals(request: EvalRunRequest | None = None) -> dict[str, Any]:
                results = [
                    run_case(case, lambda _, fixture=fixture: fixture, comparison=comparison)
                    .model_dump(mode="json")
                    for case, fixture in cases
                ]
                passed = sum(1 for r in results if r["passed"])
                return {
                    "total": len(results),
                    "passed": passed,
                    "failed": len(results) - passed,
                    "case_results": results,
                }

    return app


class _RequestBodyLimit:
    # Allow JSON escaping and ordinary audit metadata in addition to the SQL.
    max_bytes = 512 * 1024

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        size = 0

        async def bounded_receive() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > self.max_bytes:
                raise HTTPException(status_code=413, detail="Request body is too large.")
            return message

        await self.app(scope, bounded_receive, send)


def _public_validation(sql: str, validation: ValidationResult) -> dict[str, Any]:
    shown_sql, note = public_sql(sql, validation.rewritten_sql, validation.access_policy)
    errors = public_errors(validation.errors)
    return {
        "audit_id": validation.audit_id,
        "valid": validation.valid,
        "readonly": validation.readonly,
        "tables": validation.tables if validation.valid else [],
        "columns": validation.columns if validation.valid else [],
        "limit_applied": validation.limit_applied and validation.valid,
        "rewritten_sql": shown_sql,
        "risk_level": validation.risk_level,
        "blocked_reason": errors[0] if errors else None,
        "warnings": [clean_error(warning) for warning in validation.warnings],
        "errors": errors,
        "note": note,
    }


def _caller_dependency(qp: QueryPilot, api_token: str | None) -> Callable[..., QueryPilot]:
    """Resolve the caller from the bearer token and return the client acting for them.

    With ``identities`` in querypilot.yaml, a token of an identity runs the request
    as that identity (its access policy, attributes, database role; its name is
    the audit actor). The shared ``api_token``, or no token when none is
    required, is an unidentified caller: with ``access_policies`` set, it gets the
    deny policy. A token that matches nothing is refused.
    """
    registry = qp.identities
    identity_tokens = bool(registry and any(settings.token for settings in registry.settings.values()))
    shared = api_token.encode() if api_token else None

    def resolve(credentials: _Credentials) -> QueryPilot:
        presented = credentials.credentials if credentials is not None else None
        identity = registry.by_token(presented) if registry is not None else None
        if identity is not None:
            return qp.as_user(identity)
        shared_ok = (
            shared is not None and presented is not None and compare_digest(presented.encode(), shared)
        )
        if not shared_ok and (shared is not None or identity_tokens):
            raise HTTPException(401, "Valid bearer token required.", headers={"WWW-Authenticate": "Bearer"})
        return qp.as_user(None) if registry is not None else qp

    return resolve


def _require_token(token: str) -> Callable[..., None]:
    expected = token.encode()

    def require(credentials: _Credentials) -> None:
        if credentials is None or not compare_digest(credentials.credentials.encode(), expected):
            raise HTTPException(401, "Valid bearer token required.", headers={"WWW-Authenticate": "Bearer"})

    return require


def _prepare_eval_fixtures(
    suite: BenchmarkSuite, qp: QueryPilot
) -> list[tuple[BenchmarkCase, QueryPilot]]:
    source_url = make_url(qp.connector.database_url)
    source_path = sqlite_database_path(str(source_url)) if source_url.get_backend_name() == "sqlite" else None
    cases = []
    fixtures: dict[str, QueryPilot] = {}
    for case in suite.cases:
        url = make_url(suite.resolved_fixture_db(case))
        if url.drivername != "sqlite" or url.query or suite.resolved_fixture_dialect(case) != "sqlite":
            raise ValueError("HTTP evals require local SQLite fixture files.")
        path = sqlite_database_path(str(url))
        if path is None or not path.is_file():
            raise ValueError("HTTP evals require existing SQLite fixture files.")
        if source_path is not None and source_path.is_file() and path.samefile(source_path):
            raise ValueError("The HTTP eval fixture must be separate from the serving database.")
        fixture_url = f"sqlite:///{path.resolve()}"
        if fixture_url not in fixtures:
            fixtures[fixture_url] = QueryPilot.connect(
                fixture_url,
                max_rows=qp.config.max_rows,
                timeout_seconds=qp.config.timeout_seconds,
                generator=qp.generator,
                sample_values=0,
            )
        resolved = case.model_copy(deep=True, update={"fixture_db": fixture_url, "fixture_dialect": "sqlite"})
        cases.append((resolved, fixtures[fixture_url]))
    return cases


def _connect_querypilot(
    *,
    database_url: str | None,
    dialect: str | None,
    readonly: bool,
    max_rows: int,
    timeout_seconds: int,
    max_generation_attempts: int,
    allowed_tables: list[str] | None,
    blocked_tables: list[str] | None,
    safety_policy: SafetyPolicy | None,
    access_policy: AccessPolicy | None,
) -> QueryPilot:
    if database_url is None:
        raise ValueError("database_url is required when querypilot is not provided.")
    return QueryPilot.connect(
        database_url=database_url,
        dialect=dialect,
        readonly=readonly,
        max_rows=max_rows,
        timeout_seconds=timeout_seconds,
        max_generation_attempts=max_generation_attempts,
        allowed_tables=allowed_tables,
        blocked_tables=blocked_tables,
        safety_policy=safety_policy,
        access_policy=access_policy,
        audit_sink=InMemoryAuditSink(max_records=1000),
    )


def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("querypilot")
    except PackageNotFoundError:
        return "0.0.0"
