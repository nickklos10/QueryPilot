from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class MaskingRule(BaseModel):
    mode: Literal["redact", "null", "hash"] = "redact"


# Lower is stricter; when several masked columns feed one output, the strictest wins.
MASK_STRENGTH = {"null": 0, "redact": 1, "hash": 2}


class AccessPolicy(BaseModel):
    allowed_columns: dict[str, list[str]] = Field(default_factory=dict)
    blocked_columns: dict[str, list[str]] = Field(default_factory=dict)
    row_filters: dict[str, str] = Field(default_factory=dict)
    masking_rules: dict[str, dict[str, MaskingRule]] = Field(default_factory=dict)

    def masks_for(self, table_keys: set[str]) -> dict[str, str]:
        modes: dict[str, str] = {}
        for name, columns in self.masking_rules.items():
            if name.lower() in table_keys:
                for column, rule in columns.items():
                    key = column.lower()
                    previous = modes.get(key, rule.mode)
                    modes[key] = min(previous, rule.mode, key=MASK_STRENGTH.__getitem__)
        return modes

    def combine(self, other: AccessPolicy) -> AccessPolicy:
        """The stricter of two policies, applied together (a caller's policy on top of the base one).

        Blocked columns add up, allowed columns intersect for a table both name,
        row filters on the same table are ANDed, and the strictest mask wins.
        """
        allowed = {table: list(columns) for table, columns in self.allowed_columns.items()}
        for table, columns in other.allowed_columns.items():
            key = next((name for name in allowed if name.lower() == table.lower()), None)
            if key is None:
                allowed[table] = list(columns)
            else:
                keep = {column.lower() for column in columns}
                allowed[key] = [column for column in allowed[key] if column.lower() in keep]
        blocked = {table: list(columns) for table, columns in self.blocked_columns.items()}
        for table, columns in other.blocked_columns.items():
            key = next((name for name in blocked if name.lower() == table.lower()), table)
            blocked[key] = sorted({*blocked.get(key, []), *columns})
        filters = dict(self.row_filters)
        for table, condition in other.row_filters.items():
            if not condition:
                continue
            key = next((name for name in filters if name.lower() == table.lower()), None)
            if key is None or not filters[key]:
                filters[key or table] = condition
            else:
                filters[key] = f"({filters[key]}) AND ({condition})"
        masks = {table: dict(rules) for table, rules in self.masking_rules.items()}
        for table, rules in other.masking_rules.items():
            key = next((name for name in masks if name.lower() == table.lower()), table)
            current = masks.setdefault(key, {})
            for column, rule in rules.items():
                existing = next((name for name in current if name.lower() == column.lower()), None)
                if existing is None:
                    current[column] = rule
                elif MASK_STRENGTH[rule.mode] < MASK_STRENGTH[current[existing].mode]:
                    current[existing] = rule
        return AccessPolicy(
            allowed_columns=allowed, blocked_columns=blocked, row_filters=filters, masking_rules=masks
        )

    def summary(self) -> dict:
        return {
            "allowed_columns": {
                table: sorted(columns) for table, columns in self.allowed_columns.items()
            },
            "blocked_columns": {
                table: sorted(columns) for table, columns in self.blocked_columns.items()
            },
            "row_filters": dict(self.row_filters),
            "masked_columns": {
                f"{table}.{column}": rule.mode
                for table, rules in self.masking_rules.items()
                for column, rule in rules.items()
            },
        }
