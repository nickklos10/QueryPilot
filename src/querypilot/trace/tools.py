"""Which agent tools run SQL, and where their input keeps it.

A query tool is mapped by its tool name (exact, or a glob such as
``mcp__warehouse__*``) and the input field that holds the SQL. Schema tools are
the ones whose results describe a dataset's columns; their results feed the
schema cache the guard validates against.

Built in: Palantir MCP's dataset SQL tool (Spark SQL), its Ontology SQL tool and
any Ontology MCP server's ``ontology-sql`` tool (Ontology SQL, the ``foundry``
dialect), and ``query_ontology_objects``, which takes an object type and
property ids rather than SQL: the guard reads it as ``SELECT <properties> FROM
<object type>``. Schemas come from ``get_foundry_dataset_schema`` (datasets) and
``view_foundry_object_type`` (object types).
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass

FOUNDRY_SQL_TOOL = "mcp__palantir-mcp__run_sql_query_on_foundry_dataset"
FOUNDRY_SCHEMA_TOOL = "mcp__palantir-mcp__get_foundry_dataset_schema"
ONTOLOGY_SQL_TOOL = "mcp__palantir-mcp__query_ontology_using_sql"
# Ontology MCP servers are named per ontology (mcp__<server>__ontology-sql).
ONTOLOGY_MCP_SQL_TOOL = "mcp__*__ontology-sql"
ONTOLOGY_OBJECTS_TOOL = "mcp__palantir-mcp__query_ontology_objects"
OBJECT_TYPE_SCHEMA_TOOL = "mcp__palantir-mcp__view_foundry_object_type"

# How a query tool's input holds the query: SQL text, or an object type and
# property ids (query_ontology_objects), read as SELECT <properties> FROM <type>.
SQL_INPUT = "sql"
OBJECTS_INPUT = "objects"


@dataclass(frozen=True)
class QueryToolSpec:
    name: str
    sql_field: str
    dialect: str = "spark"
    # Input field that caps returned rows, when the tool has one.
    row_limit_field: str | None = None
    input_kind: str = SQL_INPUT

    def matches(self, tool_name: str) -> bool:
        return fnmatch.fnmatchcase(tool_name, self.name)

    @property
    def input_fields(self) -> tuple[str, ...]:
        """Input fields that make up the query (left out of a call's params)."""
        if self.input_kind == OBJECTS_INPUT:
            return ("objectTypeId", "propertyIds", "includeAllProperties")
        return (self.sql_field,)

    def query_sql(self, tool_input: dict) -> str | None:
        """The SQL a call runs, or None when its input holds none."""
        if self.input_kind == OBJECTS_INPUT:
            return objects_sql(tool_input)
        sql = tool_input.get(self.sql_field)
        return sql if isinstance(sql, str) and sql.strip() else None


@dataclass(frozen=True)
class SchemaToolSpec:
    name: str
    # Parser for the tool's result: "foundry" (a dataset schema) or
    # "object_type" (an object type and its properties).
    format: str = "foundry"

    def matches(self, tool_name: str) -> bool:
        return fnmatch.fnmatchcase(tool_name, self.name)


DEFAULT_QUERY_TOOLS: tuple[QueryToolSpec, ...] = (
    QueryToolSpec(FOUNDRY_SQL_TOOL, "sqlQuery", "spark", row_limit_field="rowLimit"),
    QueryToolSpec(ONTOLOGY_SQL_TOOL, "sqlQuery", "foundry", row_limit_field="rowLimit"),
    QueryToolSpec(ONTOLOGY_MCP_SQL_TOOL, "sqlQuery", "foundry"),
    QueryToolSpec(ONTOLOGY_OBJECTS_TOOL, "objectTypeId", "foundry", input_kind=OBJECTS_INPUT),
)
DEFAULT_SCHEMA_TOOLS: tuple[SchemaToolSpec, ...] = (
    SchemaToolSpec(FOUNDRY_SCHEMA_TOOL),
    SchemaToolSpec(OBJECT_TYPE_SCHEMA_TOOL, format="object_type"),
)


def objects_sql(tool_input: dict) -> str | None:
    """``query_ontology_objects`` input as the SQL the guard checks: its properties from its type."""
    object_type = tool_input.get("objectTypeId")
    if not isinstance(object_type, str) or not object_type.strip():
        return None
    properties = tool_input.get("propertyIds")
    names = [p for p in properties if isinstance(p, str) and p] if isinstance(properties, list) else []
    columns = "*" if tool_input.get("includeAllProperties") or not names else ", ".join(
        f"`{name.replace('`', '')}`" for name in names
    )
    return f"SELECT {columns} FROM `{object_type.strip().replace('`', '')}`"


@dataclass(frozen=True)
class ToolRegistry:
    query_tools: tuple[QueryToolSpec, ...] = DEFAULT_QUERY_TOOLS
    schema_tools: tuple[SchemaToolSpec, ...] = DEFAULT_SCHEMA_TOOLS

    def query_spec(self, tool_name: str) -> QueryToolSpec | None:
        return next((spec for spec in self.query_tools if spec.matches(tool_name)), None)

    def schema_spec(self, tool_name: str) -> SchemaToolSpec | None:
        return next((spec for spec in self.schema_tools if spec.matches(tool_name)), None)

    def tool_names(self) -> list[str]:
        return [spec.name for spec in (*self.query_tools, *self.schema_tools)]

    @classmethod
    def from_args(cls, tools: list[str] | None, *, include_defaults: bool = True) -> ToolRegistry:
        extra = tuple(parse_tool_spec(value) for value in tools or [])
        base = DEFAULT_QUERY_TOOLS if include_defaults else ()
        return cls(query_tools=(*extra, *base), schema_tools=DEFAULT_SCHEMA_TOOLS)


def parse_tool_spec(value: str) -> QueryToolSpec:
    """Parse ``NAME=SQL_FIELD[:DIALECT[:ROW_LIMIT_FIELD]]``.

    ``mcp__warehouse__run_query=query:snowflake`` maps the ``query`` input of
    that tool as Snowflake SQL.
    """
    name, sep, rest = value.partition("=")
    if not sep or not name.strip() or not rest.strip():
        raise ValueError(f"Expected TOOL_NAME=SQL_FIELD[:DIALECT[:ROW_LIMIT_FIELD]], got {value!r}")
    parts = rest.split(":")
    sql_field = parts[0].strip()
    dialect = parts[1].strip() if len(parts) > 1 and parts[1].strip() else "spark"
    row_limit_field = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
    return QueryToolSpec(name.strip(), sql_field, dialect, row_limit_field)
