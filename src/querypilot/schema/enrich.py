"""Apply configured descriptions to an introspected schema.

``config.descriptions`` is keyed by ``"table"`` or ``"table.column"`` (matched
case-insensitively) and overrides database comments. Sample values are not
added here: they are fetched lazily per table for the prompt (see
``querypilot.schema.sampling``), so the cached schema never holds data values.
"""
from __future__ import annotations

from querypilot.core.config import QueryPilotConfig
from querypilot.core.types import DatabaseSchema


def enrich_schema(
    schema: DatabaseSchema,
    config: QueryPilotConfig,
) -> DatabaseSchema:
    descriptions = {key.lower(): value for key, value in config.descriptions.items()}
    if not descriptions:
        return schema
    for table in schema.tables:
        keys = [table.qualified_name.lower()]
        if schema.get_table(table.name) is not None:
            keys.append(table.name.lower())
        description = next((descriptions[key] for key in keys if key in descriptions), None)
        if description is not None:
            table.comment = description
            table.comment_is_trusted = True
        for column in table.columns:
            names = [f"{key}.{column.name.lower()}" for key in keys]
            description = next((descriptions[name] for name in names if name in descriptions), None)
            if description is not None:
                column.comment = description
                column.comment_is_trusted = True
    return schema
