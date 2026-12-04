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
