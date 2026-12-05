"""An offline generator that makes the mistakes models make, so CI can measure the repair loop.

``FaultInjectingSQLGenerator`` answers each question with the suite's own gold
SQL, broken on purpose on the first attempt: a misspelled column, a table that
does not exist, a function the database lacks, or a filter whose literal has the
wrong case (so the result comes back empty). Its repair returns the gold. Which
fault a case gets is fixed by the question, so a run is reproducible and a
baseline can be committed.

What a run measures is the pipeline, not a model: whether validation feedback,
deterministic fixes, database-error feedback and the empty-result review each
lead to a correct answer within the attempt budget, on realistic queries.
"""
from __future__ import annotations

import zlib
from collections.abc import Callable, Iterable

import sqlglot
from sqlglot import exp

from querypilot.core.types import DatabaseSchema, GeneratedSQL, ValidationResult
from querypilot.evals.suite import BenchmarkCase
from querypilot.verified.store import normalize_question

FAULTS = ("column", "table", "function", "literal_case", "none")
_AGGREGATES = (exp.Sum, exp.Avg, exp.Max, exp.Min, exp.Count)


class FaultInjectingSQLGenerator:
    """Gold SQL with one injected fault on the first attempt; the gold on repair."""

    model = "faults"

    def __init__(self, gold: dict[str, str], *, dialect: str = "sqlite") -> None:
        self.dialect = dialect
        self._gold = {normalize_question(question): sql for question, sql in gold.items()}

    @classmethod
    def from_cases(cls, cases: Iterable[BenchmarkCase], *, dialect: str = "sqlite") -> FaultInjectingSQLGenerator:
        gold = {case.question: case.gold_sql for case in cases if case.question and case.gold_sql}
        return cls(gold, dialect=dialect)

    def generate(self, question: str, schema: DatabaseSchema, max_rows: int) -> GeneratedSQL:
        gold = self._lookup(question)
        if gold is None:
            return _no_gold(question)
        fault, sql = inject_fault(gold, question, self.dialect)
        return GeneratedSQL(question=question, sql=sql, explanation=f"fault: {fault}")

    def repair(
        self,
        question: str,
        schema: DatabaseSchema,
        max_rows: int,
        previous_sql: str,
        validation: ValidationResult,
    ) -> GeneratedSQL:
        gold = self._lookup(question)
        if gold is None:
            return _no_gold(question)
        return GeneratedSQL(question=question, sql=gold, explanation="repaired: gold")

    def _lookup(self, question: str) -> str | None:
        return self._gold.get(normalize_question(question))


def fault_for(question: str) -> str:
    """The fault a question starts from; when it can't apply to the query, the next one does."""
    return FAULTS[zlib.crc32(normalize_question(question).encode()) % len(FAULTS)]


def inject_fault(sql: str, question: str, dialect: str = "sqlite") -> tuple[str, str]:
    """``(fault, broken_sql)``: the question's fault, or the next that applies to this query."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.ParseError:
        return "none", sql
    first = fault_for(question)
    if first == "none":
        return first, sql
    faults = list(_INJECTORS)
    start = faults.index(first)
    for offset in range(len(faults)):
        fault = faults[(start + offset) % len(faults)]
        broken = _INJECTORS[fault](tree.copy())
        if broken is not None:
            return fault, broken.sql(dialect=dialect)
    return "none", sql


def _misspell_column(tree: exp.Expression) -> exp.Expression | None:
    # Drop a letter from a selected column: the near-miss a model makes.
    for column in tree.find_all(exp.Column):
        name = column.name
        if len(name) > 3 and column.find_ancestor(exp.Select) is not None:
            column.set("this", exp.to_identifier(name[:-2] + name[-1]))
            return tree
    return None


def _unknown_table(tree: exp.Expression) -> exp.Expression | None:
    for table in tree.find_all(exp.Table):
        if table.name:
            table.set("this", exp.to_identifier(f"{table.name}_history"))
            return tree
    return None


def _missing_function(tree: exp.Expression) -> exp.Expression | None:
    # SUM(x) -> SUM_TOTAL(x): parses and validates, then the database rejects it.
    for func in tree.find_all(*_AGGREGATES):
        if isinstance(func, exp.Count) and isinstance(func.this, exp.Star):
            continue
        name = f"{func.key.upper()}_TOTAL"
        func.replace(exp.Anonymous(this=name, expressions=[func.this.copy()]))
        return tree
    return None


def _wrong_literal_case(tree: exp.Expression) -> exp.Expression | None:
    # status = 'active' -> status = 'ACTIVE': valid, runs, and returns nothing.
    # Only where an empty filter means an empty result (not a scalar aggregate's one row).
    select = tree.find(exp.Select)
    if select is None or (select.find(*_AGGREGATES) is not None and select.args.get("group") is None):
        return None
    for eq in tree.find_all(exp.EQ):
        literal = eq.expression
        if isinstance(literal, exp.Literal) and literal.is_string and literal.this.swapcase() != literal.this:
            literal.replace(exp.Literal.string(literal.this.swapcase()))
            return tree
    return None


_INJECTORS: dict[str, Callable[[exp.Expression], exp.Expression | None]] = {
    "column": _misspell_column,
    "table": _unknown_table,
    "function": _missing_function,
    "literal_case": _wrong_literal_case,
}


def _no_gold(question: str) -> GeneratedSQL:
    return GeneratedSQL(question=question, sql=None, errors=["The faults generator has no gold SQL for this question."])
