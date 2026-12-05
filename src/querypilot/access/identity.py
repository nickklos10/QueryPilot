"""Per-user identity: who is asking, and which access policy their queries run under.

``querypilot.yaml`` names the callers and maps them (or their groups) to policies::

    identities:
      alice:
        token: ${ALICE_API_TOKEN}      # bearer token for the HTTP and MCP servers
        groups: [emea]
        attributes: {tenant_id: 1}     # referenced by row filters as :user.tenant_id
        db_role: analyst_emea          # Postgres SET ROLE for her queries
    access_policies:
      - name: emea
        groups: [emea]
        row_filters: {orders: "tenant_id = :user.tenant_id"}
        blocked_columns: {customers: [email]}

A caller's policy is the first rule that names the caller or one of their
groups, applied on top of the base ``access_policy`` (the stricter of the two
wins). When ``access_policies`` is set, a caller no rule matches, or a request
with no identity at all, gets the deny policy: no table is readable.

Identity attributes reach the database as bind parameters, never as SQL text.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from hmac import compare_digest
from typing import TYPE_CHECKING

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
)

from querypilot.access.policy import AccessPolicy

if TYPE_CHECKING:
    from querypilot.core.config import QueryPilotConfig

ATTRIBUTE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Strict types first, so true stays a bool and 1 an int.
AttributeValue = StrictBool | StrictInt | StrictFloat | str
# policy_name of a caller no access_policies rule matches.
DENY_POLICY = "deny"


def _check_attributes(value: dict[str, AttributeValue]) -> dict[str, AttributeValue]:
    for name in value:
        if not ATTRIBUTE_NAME.fullmatch(name):
            raise ValueError(f"Identity attribute names must be identifiers (letters, digits, _): {name!r}")
    return value


class Identity(BaseModel):
    """A resolved caller."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    groups: list[str] = Field(default_factory=list)
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)
    # Postgres role the caller's queries run as (SET LOCAL ROLE), so row-level
    # security in the database applies on top of QueryPilot's policy.
    db_role: str | None = None
    # A connection URL of the caller's own (e.g. a Snowflake or Databricks URL
    # carrying their OAuth token); their queries run on it instead of the shared one.
    database_url: str | None = Field(default=None, repr=False)

    _attributes = field_validator("attributes")(_check_attributes)


class IdentitySettings(BaseModel):
    """One entry under ``identities:`` in querypilot.yaml."""

    model_config = ConfigDict(extra="forbid")

    token: str | None = Field(default=None, repr=False)
    groups: list[str] = Field(default_factory=list)
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)
    db_role: str | None = None
    database_url: str | None = Field(default=None, repr=False)

    _attributes = field_validator("attributes")(_check_attributes)


class PolicyRule(AccessPolicy):
    """One entry under ``access_policies:``: who it applies to and what they may read."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    users: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)
    allowed_tables: list[str] | None = None
    blocked_tables: list[str] | None = None

    def matches(self, identity: Identity) -> bool:
        if identity.name in self.users:
            return True
        return bool(set(self.groups) & set(identity.groups))

    def access_policy(self) -> AccessPolicy:
        return AccessPolicy(
            allowed_columns=self.allowed_columns,
            blocked_columns=self.blocked_columns,
            row_filters=self.row_filters,
            masking_rules=self.masking_rules,
        )


class IdentityRegistry:
    """Known callers (``identities:``) and the rules that map them to policies (``access_policies:``)."""

    def __init__(
        self,
        identities: Mapping[str, IdentitySettings | Mapping] | None = None,
        policies: Sequence[PolicyRule | Mapping] | None = None,
    ) -> None:
        self.settings: dict[str, IdentitySettings] = {
            name: settings if isinstance(settings, IdentitySettings) else IdentitySettings.model_validate(settings)
            for name, settings in (identities or {}).items()
        }
        self.policies: list[PolicyRule] = [
            rule if isinstance(rule, PolicyRule) else PolicyRule.model_validate(rule) for rule in (policies or [])
        ]
        names = [rule.name for rule in self.policies]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"Duplicate access_policies names: {', '.join(duplicates)}")
        if DENY_POLICY in names:
            raise ValueError(f"{DENY_POLICY!r} is reserved for callers no access policy matches.")
        tokens = [settings.token for settings in self.settings.values() if settings.token]
        if len(tokens) != len(set(tokens)):
            raise ValueError("Two identities share a token; every identity needs its own.")

    def __bool__(self) -> bool:
        return bool(self.settings or self.policies)

    @property
    def enforcing(self) -> bool:
        """True when access_policies is set: unknown callers are denied."""
        return bool(self.policies)

    def get(self, name: str) -> Identity | None:
        """The identity registered under ``name``, or None."""
        settings = self.settings.get(name)
        if settings is None:
            return None
        return Identity(name=name, **settings.model_dump(exclude={"token"}))

    def resolve(self, name: str | None) -> Identity | None:
        """The registered identity, or a bare one (no groups or attributes) for another name."""
        if not name:
            return None
        return self.get(name) or Identity(name=name)

    def by_token(self, token: str | None) -> Identity | None:
        """The identity whose token is ``token`` (compared in constant time), or None."""
        if not token:
            return None
        presented = token.encode()
        found: str | None = None
        for name, settings in self.settings.items():
            if settings.token and compare_digest(settings.token.encode(), presented):
                found = name
        return self.get(found) if found is not None else None

    def token_for(self, name: str) -> str | None:
        settings = self.settings.get(name)
        return settings.token if settings is not None else None

    def policy_for(self, identity: Identity | None) -> PolicyRule | None:
        """The first rule naming the caller or one of their groups; None when none does."""
        if identity is None:
            return None
        return next((rule for rule in self.policies if rule.matches(identity)), None)

    def scoped_config(self, base: QueryPilotConfig, identity: Identity | None) -> QueryPilotConfig:
        """``base`` with the caller's policy applied on top and their attributes bound."""
        updates: dict = {
            "identity_attributes": dict(identity.attributes) if identity is not None else {},
            "policy_name": None,
            "deny_all": base.deny_all,
        }
        if not self.enforcing:
            return base.model_copy(update=updates)
        rule = self.policy_for(identity)
        if rule is None:
            updates.update(policy_name=DENY_POLICY, deny_all=True)
            return base.model_copy(update=updates)
        allowed, empty = _intersect(base.allowed_tables, rule.allowed_tables)
        blocked = sorted({*(base.blocked_tables or []), *(rule.blocked_tables or [])}, key=str.lower)
        updates.update(
            policy_name=rule.name,
            access_policy=base.access_policy.combine(rule.access_policy()),
            allowed_tables=allowed,
            blocked_tables=blocked or None,
            deny_all=base.deny_all or empty,
        )
        return base.model_copy(update=updates)


def _intersect(base: list[str] | None, rule: list[str] | None) -> tuple[list[str] | None, bool]:
    """Allowed tables both lists permit (None: no restriction), and whether that leaves none."""
    if not base:
        return (list(rule) if rule else None), False
    if not rule:
        return list(base), False
    keep = {name.lower() for name in rule}
    both = [name for name in base if name.lower() in keep]
    return (both or None), not both
