"""The ``foundry`` sqlglot dialect: Ontology SQL, parsed as Spark, with its limits as rules.

Ontology SQL (Palantir MCP's ``query_ontology_using_sql``, Ontology MCP's
``ontology-sql``) reads like Spark SQL over object types, but rejects some Spark
functions. The rules below are the ones the engine reports as "Unsupported
function" in recorded sessions and that no successful query used:

* ``IF(condition, a, b)``: the guard sends back the query rewritten with
  ``CASE WHEN condition THEN a ELSE b END``;
* ``DATE(x)``, ``CONCAT(...)``, ``CONCAT_WS(...)`` and ``EXCEPT ALL``, each
  with the supported alternative.

The rules run only for the ``foundry`` dialect; Spark SQL on datasets accepts
all of these.
"""
from __future__ import annotations

import itertools

import sqlglot
from sqlglot import exp
from sqlglot.dialects.spark import Spark
from sqlglot.tokens import TokenType

FOUNDRY_DIALECT = "foundry"


class Foundry(Spark):
    """Ontology SQL. Registered with sqlglot as ``foundry`` by subclassing."""


_UNSUPPORTED_CALLS = {
    "DATE": "Ontology SQL has no DATE(); format dates with DATE_FORMAT(col, 'yyyy-MM-dd') "
    "or compare with DATE 'YYYY-MM-DD' literals.",
    "CONCAT": "Ontology SQL has no CONCAT(); join strings with ||.",
    "CONCAT_WS": "Ontology SQL has no CONCAT_WS(); join strings with ||.",
}


def ontology_sql_problems(sql: str, expression: exp.Expression) -> tuple[list[str], str | None]:
    """What Ontology SQL will reject in ``sql``, and the query rewritten without IF() when that is all."""
    problems: list[str] = []
    calls = _function_calls(sql)
    rewritten: str | None = None
    if "IF" in calls:
        rewritten = _without_if(expression)
        message = "Ontology SQL has no IF(condition, a, b); use CASE WHEN condition THEN a ELSE b END."
        if rewritten is not None:
            message += f" Rewritten:\n```sql\n{rewritten}\n```"
        problems.append(message)
    for name, message in _UNSUPPORTED_CALLS.items():
        if name in calls:
            problems.append(message)
    if _has_except_all(sql):
        problems.append("Ontology SQL has no EXCEPT ALL; use EXCEPT (it removes duplicates).")
    return problems, rewritten if len(problems) == 1 else None


def _function_calls(sql: str) -> set[str]:
    """Names written as ``NAME(`` outside strings and comments."""
    try:
        tokens = Foundry().tokenize(sql)
    except Exception:  # noqa: BLE001 - unreadable SQL is left to the engine
        return set()
    names: set[str] = set()
    for current, following in itertools.pairwise(tokens):
        if following.token_type == TokenType.L_PAREN and current.token_type not in (
            TokenType.STRING,
            TokenType.IDENTIFIER,
        ):
            names.add(current.text.upper())
    return names


def _has_except_all(sql: str) -> bool:
    try:
        tokens = Foundry().tokenize(sql)
    except Exception:  # noqa: BLE001
        return False
    return any(
        current.token_type == TokenType.EXCEPT and following.token_type == TokenType.ALL
        for current, following in itertools.pairwise(tokens)
    )


def _without_if(expression: exp.Expression) -> str | None:
    rewritten = expression.copy()
    replaced = False
    for node in list(rewritten.find_all(exp.If)):
        if isinstance(node.parent, exp.Case):
            continue
        case = exp.Case(ifs=[exp.If(this=node.this, true=node.args.get("true"))])
        if node.args.get("false") is not None:
            case.set("default", node.args["false"])
        node.replace(case)
        replaced = True
    if not replaced:
        return None
    try:
        return rewritten.sql(dialect=FOUNDRY_DIALECT)
    except sqlglot.errors.SqlglotError:
        return None
