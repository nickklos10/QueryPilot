"""Fetch dataset schemas from Foundry's API, so the guard need not wait for the agent.

With ``FOUNDRY_HOST`` and ``FOUNDRY_TOKEN`` set (the user's own token), the guard
fetches a dataset's schema the first time a query names it, and again before it
blocks a query on a cached schema it has not fetched in the last few minutes
(the dataset may have been rebuilt with new columns). Datasets are named by RID
or by path; a path is resolved with ``getByPath``. Object types are not fetched:
their schemas come from ``view_foundry_object_type`` results.

Endpoints (Foundry API v2):
  GET /api/v2/datasets/{datasetRid}/getSchema        fieldSchemaList, endTransactionRid
  GET /api/v2/filesystem/resources/getByPath?path=   rid, path, updatedTime

Every failure (no access, network, timeout, unexpected body) returns None, and
the guard fails open.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from querypilot.trace.schema_cache import (
    FOUNDRY_RID,
    SOURCE_API,
    CachedColumn,
    CachedDataset,
)

DEFAULT_TIMEOUT_SECONDS = 5.0
# Total request time one hook call may spend, so a query naming several
# unreachable datasets cannot hold the tool call for long.
HOOK_BUDGET_SECONDS = 12.0

# (url, headers, timeout) -> parsed JSON body; raises on any failure.
Transport = Callable[[str, dict[str, str], float], Any]


def _urllib_transport(url: str, headers: dict[str, str], timeout: float) -> Any:
    request = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class FoundrySchemaFetcher:
    def __init__(
        self,
        host: str,
        token: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Transport | None = None,
        budget: float | None = None,
    ) -> None:
        host = host.strip().rstrip("/")
        if not host.startswith(("https://", "http://")):
            host = f"https://{host}"
        self.base_url = host
        self._token = token
        self.timeout = timeout
        self._transport = transport or _urllib_transport
        # Total seconds of requests allowed (None: no limit), and seconds spent.
        self.budget = budget
        self.spent = 0.0
        # Calls made and failures seen, for reports.
        self.calls = 0
        self.errors: list[str] = []
        # True when the last fetch was skipped because the budget was spent.
        self.skipped = False

    @property
    def exhausted(self) -> bool:
        """True once the time budget is spent; later fetches return None without trying."""
        return self.budget is not None and self.spent >= self.budget

    @classmethod
    def from_env(
        cls, environ: dict[str, str] | None = None, *, budget: float | None = None
    ) -> FoundrySchemaFetcher | None:
        """A fetcher from ``FOUNDRY_HOST`` and ``FOUNDRY_TOKEN``; None unless both are set."""
        env = os.environ if environ is None else environ
        host, token = env.get("FOUNDRY_HOST", "").strip(), env.get("FOUNDRY_TOKEN", "").strip()
        if not host or not token:
            return None
        return cls(host, token, budget=budget)

    def fetch(self, ref: str) -> CachedDataset | None:
        """The schema of the dataset ``ref`` (a RID or a path), or None."""
        self.skipped = False
        ref = ref.strip().strip("`\"")
        path: str | None = None
        if FOUNDRY_RID.fullmatch(ref):
            rid = ref
        elif ref.startswith("/"):
            resource = self._get("/api/v2/filesystem/resources/getByPath", {"path": ref})
            rid = resource.get("rid") if isinstance(resource, dict) else None
            if not isinstance(rid, str) or not FOUNDRY_RID.fullmatch(rid):
                return None
            path = str(resource.get("path") or ref)
        else:
            return None
        body = self._get(f"/api/v2/datasets/{urllib.parse.quote(rid, safe='')}/getSchema", {})
        if not isinstance(body, dict):
            return None
        fields = (body.get("schema") or {}).get("fieldSchemaList")
        if not isinstance(fields, list):
            return None
        columns = [
            CachedColumn(
                name=str(item["name"]),
                type=str(item.get("type") or "UNKNOWN"),
                description=str((item.get("customMetadata") or {}).get("description") or ""),
            )
            for item in fields
            if isinstance(item, dict) and item.get("name")
        ]
        if not columns:
            return None
        return CachedDataset(
            key=rid,
            path=path,
            columns=columns,
            source=SOURCE_API,
            transaction=body.get("endTransactionRid"),
        )

    def _get(self, endpoint: str, params: dict[str, str]) -> Any:
        if self.exhausted:
            self.skipped = True
            return None
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        timeout = self.timeout if self.budget is None else max(0.5, min(self.timeout, self.budget - self.spent))
        self.calls += 1
        started = time.monotonic()
        try:
            return self._transport(
                f"{self.base_url}{endpoint}{query}",
                {"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
                timeout,
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            # The message never includes the token; keep it short.
            self.errors.append(f"{endpoint}: {type(exc).__name__}: {str(exc)[:120]}")
            return None
        finally:
            self.spent += time.monotonic() - started
