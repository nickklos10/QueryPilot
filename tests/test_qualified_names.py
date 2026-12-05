"""catalog.schema.table names: BigQuery projects, Snowflake databases, Databricks and Trino catalogs."""
from __future__ import annotations

import pytest
from sqlalchemy.engine import make_url

from querypilot.access import AccessPolicy
from querypilot.core.config import QueryPilotConfig
from querypilot.core.types import ColumnSchema, DatabaseSchema, TableSchema
from querypilot.generation.prompt_builder import render_table
from querypilot.schema.introspector import _split_qualified, connection_catalog
from querypilot.validation.validator import SQLValidator


def bigquery_schema() -> DatabaseSchema:
    return DatabaseSchema(
        dialect="bigquery",
        default_catalog="my-proj",
        tables=[
            TableSchema(
                name="wikipedia",
                schema_name="samples",
                catalog="bigquery-public-data",
                columns=[ColumnSchema(name="title", type="STRING"), ColumnSchema(name="views", type="INT64")],
            ),
            TableSchema(
                name="events",
                schema_name="analytics",
                columns=[ColumnSchema(name="event_date", type="DATE"), ColumnSchema(name="tenant", type="INT64")],
            ),
        ],
    )


def validate(sql: str, schema: DatabaseSchema, **config):
    return SQLValidator(QueryPilotConfig(dialect=schema.dialect, **config)).validate(sql, schema)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT title FROM `bigquery-public-data.samples.wikipedia`",
        "SELECT title FROM `bigquery-public-data`.samples.wikipedia",
        "SELECT title FROM bigquery-public-data.samples.wikipedia",
    ],
)
def test_bigquery_three_part_names_resolve(sql: str) -> None:
    result = validate(sql, bigquery_schema())
    assert result.valid, result.errors
    assert result.tables == ["bigquery-public-data.samples.wikipedia"]
    assert "bigquery-public-data" in result.rewritten_sql


def test_the_connections_own_project_may_be_named_or_left_out() -> None:
    schema = bigquery_schema()
    assert validate("SELECT event_date FROM `my-proj.analytics.events`", schema).valid
    assert validate("SELECT event_date FROM analytics.events", schema).valid


def test_a_name_without_its_catalog_never_reaches_another_catalogs_table() -> None:
    schema = bigquery_schema()
    # samples.wikipedia means my-proj.samples.wikipedia, which is not in the schema.
    assert validate("SELECT title FROM samples.wikipedia", schema).errors[0] == "Unknown table: samples.wikipedia"
    assert not validate("SELECT event_date FROM `other-proj.analytics.events`", schema).valid


def test_rewrite_pins_the_catalog_of_a_foreign_table() -> None:
    policy = AccessPolicy(row_filters={"bigquery-public-data.samples.wikipedia": "views > 10"})
    result = validate("SELECT title FROM `bigquery-public-data`.samples.wikipedia", bigquery_schema(), access_policy=policy)
    assert result.valid, result.errors
    assert "views > 10" in result.rewritten_sql
    assert "bigquery-public-data" in result.rewritten_sql


def test_allowlists_without_a_catalog_do_not_grant_another_catalogs_table() -> None:
    schema = bigquery_schema()
    sql = "SELECT title FROM `bigquery-public-data.samples.wikipedia`"
    assert not validate(sql, schema, allowed_tables=["samples.wikipedia"]).valid
    assert validate(sql, schema, allowed_tables=["bigquery-public-data.samples.wikipedia"]).valid
    # Denials apply however the table is named.
    assert not validate(sql, schema, blocked_tables=["wikipedia"]).valid


@pytest.mark.parametrize(
    ("dialect", "catalog", "schema_name", "table", "sql"),
    [
        ("snowflake", "ANALYTICS", "PUBLIC", "EVENTS", "SELECT ID FROM ANALYTICS.PUBLIC.EVENTS"),
        ("databricks", "main", "sales", "orders", "SELECT id FROM main.sales.orders"),
        ("trino", "hive", "web", "events", "SELECT id FROM hive.web.events"),
    ],
)
def test_three_part_names_on_other_warehouses(dialect, catalog, schema_name, table, sql) -> None:
    schema = DatabaseSchema(
        dialect=dialect,
        default_catalog=catalog.lower(),
        tables=[TableSchema(name=table, schema_name=schema_name, columns=[ColumnSchema(name="id", type="INT")])],
    )
    result = validate(sql, schema)
    assert result.valid, result.errors
    assert not validate(sql.replace(catalog, "other_catalog"), schema).valid


def test_connection_catalog_comes_from_the_url() -> None:
    assert connection_catalog(make_url("bigquery://my-proj/analytics")) == "my-proj"
    assert connection_catalog(make_url("snowflake://u@acct/ANALYTICS/PUBLIC")) == "ANALYTICS"
    assert connection_catalog(make_url("trino://u@host:8080/hive/web")) == "hive"
    assert connection_catalog(make_url("databricks://token:x@host?http_path=/sql&catalog=main")) == "main"
    assert connection_catalog(make_url("postgresql://u@h/db")) is None


def test_introspected_dotted_names_are_split_into_parts() -> None:
    # sqlalchemy-bigquery lists "dataset.table" when the URL names no dataset.
    listed = _split_qualified(TableSchema(name="analytics.events"), "bigquery", "my-proj")
    assert (listed.catalog, listed.schema_name, listed.name) == (None, "analytics", "events")
    foreign = _split_qualified(TableSchema(name="wikipedia", schema_name="bigquery-public-data.samples"), "bigquery", "my-proj")
    assert (foreign.catalog, foreign.schema_name) == ("bigquery-public-data", "samples")
    own = _split_qualified(TableSchema(name="t", schema_name="my-proj.analytics"), "bigquery", "my-proj")
    assert own.catalog is None
    # A dot in another engine's table name is kept.
    assert _split_qualified(TableSchema(name="a.b"), "postgres", None).name == "a.b"


def test_prompt_shows_the_full_name_of_a_foreign_table() -> None:
    rendered = render_table(bigquery_schema().tables[0], "bigquery")
    assert rendered.startswith("CREATE TABLE `bigquery-public-data`.samples.wikipedia")
