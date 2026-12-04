from __future__ import annotations

from collections.abc import Callable
from hmac import compare_digest
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict
from sqlalchemy.engine import make_url

from querypilot import QueryPilot
from querypilot.access import AccessPolicy
from querypilot.audit import AuditMetadata, InMemoryAuditSink
from querypilot.connectors.sqlite import sqlite_database_path
from querypilot.core.config import SafetyPolicy
from querypilot.evals.pipeline import run_case
from querypilot.evals.suite import BenchmarkCase, BenchmarkSuite

_bearer = HTTPBearer(auto_error=False)
_Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


class QuestionRequest(BaseModel):
    question: str
    metadata: AuditMetadata | None = None


class SQLRequest(BaseModel):
    sql: str
    metadata: AuditMetadata | None = None


class SchemaSearchRequest(BaseModel):
    query: str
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
    app.state.querypilot = qp
    api_access = [Depends(_require_token(api_token))] if api_token else []

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/schema", dependencies=api_access)
    def get_schema() -> dict[str, Any]:
        # The policy-visible schema: blocked tables and hidden columns are left out.
        return qp.visible_schema().model_dump()

    @app.post("/search-schema", dependencies=api_access)
    def search_schema(request: SchemaSearchRequest) -> list[dict[str, Any]]:
        scoped_qp = qp.with_audit_metadata(request.metadata)
        return [match.model_dump() for match in scoped_qp.search_schema(request.query)]

    @app.post("/ask", dependencies=api_access)
    def ask(request: QuestionRequest) -> dict[str, Any]:
        scoped_qp = qp.with_audit_metadata(request.metadata)
        try:
            return scoped_qp.ask(request.question).model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/generate-sql", dependencies=api_access)
    def generate_sql(request: QuestionRequest) -> dict[str, Any]:
        scoped_qp = qp.with_audit_metadata(request.metadata)
        return scoped_qp.generate_sql(request.question).model_dump()

    @app.post("/validate-sql", dependencies=api_access)
    def validate_sql(request: SQLRequest) -> dict[str, Any]:
        scoped_qp = qp.with_audit_metadata(request.metadata)
        return scoped_qp.validate_sql(request.sql).model_dump()

    @app.post("/execute-sql", dependencies=api_access)
    def execute_sql(request: SQLRequest) -> dict[str, Any]:
        scoped_qp = qp.with_audit_metadata(request.metadata)
        try:
            return scoped_qp.execute_sql(request.sql).model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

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
