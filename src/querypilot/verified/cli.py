"""`querypilot verified`: add, import, review and approve verified queries."""
from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path

from querypilot.verified.store import (
    APPROVED,
    DEFAULT_STORE_PATH,
    PROPOSED,
    VerifiedStore,
)

_QUESTION_WIDTH = 60


def add_verified_parser(subparsers) -> None:
    from querypilot.quickstart import add_connection_args

    parser = subparsers.add_parser(
        "verified", help="Manage verified queries: approved SQL answered without a model call."
    )
    sub = parser.add_subparsers(dest="verified_command", required=True)

    add = sub.add_parser("add", help="Validate SQL against the database and store it as an approved answer.")
    add.add_argument("--question", required=True)
    add.add_argument("--sql", required=True)
    add.add_argument(
        "--policy",
        default=None,
        help=(
            "Serve the entry only to callers under this access_policies rule (default: the "
            "--user's policy, or every caller when access_policies is not set)."
        ),
    )
    _add_approver_arg(add)
    _add_store_arg(add)
    add_connection_args(add, generator=False)

    imp = sub.add_parser(
        "import", help="Propose successful questions from an audit log or recovered trace chains."
    )
    source = imp.add_mutually_exclusive_group(required=True)
    source.add_argument("--audit-jsonl", help="Audit JSONL written by JSONLAuditSink.")
    source.add_argument(
        "--trace-chains", help="Recovered retry chains from `querypilot trace doctor --export-replay`."
    )
    _add_store_arg(imp)
    imp.add_argument("--config", default=None, help="Project config file (default: ./querypilot.yaml).")

    listing = sub.add_parser("list", help="List entries; shows which are stale when a database is configured.")
    listing.add_argument("--status", choices=(APPROVED, PROPOSED, "all"), default="all")
    listing.add_argument("--json", action="store_true", help="Print entries (with their SQL) as JSON.")
    _add_store_arg(listing)
    add_connection_args(listing, generator=False)

    approve = sub.add_parser(
        "approve", help="Validate proposed entries against the database and approve them."
    )
    approve.add_argument("ids", nargs="*", type=int, help="Entry ids (see `querypilot verified list`).")
    approve.add_argument("--all", action="store_true", help="Approve every proposed entry.")
    _add_approver_arg(approve)
    _add_store_arg(approve)
    add_connection_args(approve, generator=False)

    remove = sub.add_parser("remove", help="Delete entries (proposed or approved).")
    remove.add_argument("ids", nargs="+", type=int)
    _add_store_arg(remove)
    remove.add_argument("--config", default=None, help="Project config file (default: ./querypilot.yaml).")


def run_verified(args: argparse.Namespace) -> int:
    store = VerifiedStore(_store_path(args))
    try:
        command = args.verified_command
        if command == "add":
            return _add(args, store)
        if command == "import":
            return _import(args, store)
        if command == "list":
            return _list(args, store)
        if command == "approve":
            return _approve(args, store)
        if command == "remove":
            removed = store.remove(args.ids)
            print(f"Removed {removed} entr{'y' if removed == 1 else 'ies'}.")
            return 0 if removed else 1
        raise SystemExit(f"Unknown verified subcommand: {command}")
    finally:
        store.close()


def _add(args: argparse.Namespace, store: VerifiedStore) -> int:
    from querypilot.verified.approval import add_verified

    qp = _connect(args)
    try:
        entry = add_verified(
            qp,
            store,
            args.question,
            args.sql,
            approved_by=args.approved_by or _login_name(),
            policy=args.policy or qp.config.policy_name,
        )
    except ValueError as exc:
        raise SystemExit(f"Not added: {exc}") from exc
    print(f"Added verified query {entry.id} (tables: {', '.join(entry.tables)}) to {store.path}")
    return 0


def _import(args: argparse.Namespace, store: VerifiedStore) -> int:
    from querypilot.verified.approval import propose_from_jsonl

    path, source = (args.audit_jsonl, "audit") if args.audit_jsonl else (args.trace_chains, "trace")
    try:
        result = propose_from_jsonl(store, path, source=source)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    print(f"Proposed {len(result.proposed)} entries in {store.path}.")
    if result.duplicates:
        print(f"  Skipped {result.duplicates} questions that already have an entry.")
    if result.ineligible:
        print(f"  Skipped {result.ineligible} records (not a successful, unmasked ask with rows).")
    if result.proposed:
        print("Review them with `querypilot verified list --status proposed`, then "
              "`querypilot verified approve ID ...`.")
    return 0


def _list(args: argparse.Namespace, store: VerifiedStore) -> int:
    entries = store.entries(None if args.status == "all" else args.status)
    schema = _schema_if_configured(args)
    rows = []
    for entry in entries:
        stale = None if schema is None or not entry.approved else entry.is_stale(schema)
        rows.append((entry, stale))
    if args.json:
        payload = [
            {
                "id": entry.id,
                "status": entry.status,
                "stale": stale,
                "question": entry.question,
                "sql": entry.sql,
                "tables": entry.tables,
                "approved_by": entry.approved_by,
                "approved_at": entry.approved_at.isoformat() if entry.approved_at else None,
                "source": entry.source,
                "policy": entry.policy,
            }
            for entry, stale in rows
        ]
        print(json.dumps(payload, indent=2))
        return 0
    if not rows:
        print(f"No verified queries in {store.path}.")
        return 0
    print(f"{'id':>4}  {'status':<8}  {'stale':<5}  {'source':<6}  question")
    for entry, stale in rows:
        flag = "-" if stale is None else ("yes" if stale else "no")
        question = entry.question
        if len(question) > _QUESTION_WIDTH:
            question = question[: _QUESTION_WIDTH - 1] + "…"
        print(f"{entry.id:>4}  {entry.status:<8}  {flag:<5}  {entry.source:<6}  {question}")
    if schema is not None and any(stale for _, stale in rows):
        print("\nStale entries (a table changed since approval) are used only as examples; "
              "re-approve them with `querypilot verified approve ID`.")
    return 0


def _approve(args: argparse.Namespace, store: VerifiedStore) -> int:
    from querypilot.verified.approval import approve_verified

    if args.all == bool(args.ids):
        raise SystemExit("Give entry ids or --all (not both).")
    ids = [entry.id for entry in store.entries(PROPOSED)] if args.all else args.ids
    if not ids:
        print("Nothing to approve.")
        return 0
    qp = _connect(args)
    failures = 0
    for entry_id in ids:
        try:
            entry = approve_verified(qp, store, entry_id, approved_by=args.approved_by or _login_name())
        except (KeyError, ValueError) as exc:
            failures += 1
            print(f"  {entry_id}: not approved: {str(exc).strip(chr(39))}")
        else:
            print(f"  {entry.id}: approved ({entry.question})")
    print(f"Approved {len(ids) - failures} of {len(ids)}.")
    return 1 if failures else 0


def _connect(args: argparse.Namespace):
    from querypilot.generation.sql_generator import DemoSQLGenerator
    from querypilot.project import connect_project
    from querypilot.quickstart import _access_policy, _project_config

    config = _project_config(args)
    try:
        # Only validation and the schema are needed: no model.
        return connect_project(
            config,
            database_url=args.database_url,
            dialect=args.dialect,
            max_rows=args.max_rows,
            timeout_seconds=args.timeout_seconds,
            access_policy=_access_policy(args.access_policy_json),
            generator=DemoSQLGenerator(),
        )
    except (ValueError, ImportError, FileNotFoundError) as exc:
        raise SystemExit(str(exc)) from exc


def _schema_if_configured(args: argparse.Namespace):
    from querypilot.quickstart import _project_config

    if not (args.database_url or _project_config(args).database_url):
        return None
    try:
        return _connect(args).get_schema()
    except Exception as exc:  # noqa: BLE001 - staleness is optional in a listing
        print(f"(Could not read the database schema, so staleness is not shown: {exc})")
        return None


def _store_path(args: argparse.Namespace) -> Path:
    if args.store:
        return Path(args.store)
    from querypilot.quickstart import _project_config

    configured = _project_config(args).verified.path
    return Path(configured) if configured else DEFAULT_STORE_PATH


def _add_store_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--store",
        default=None,
        help=f"Verified query file (default: verified.path in querypilot.yaml, else {DEFAULT_STORE_PATH}).",
    )


def _add_approver_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--approved-by", default=None, help="Who approved the SQL (default: your login name)."
    )


def _login_name() -> str | None:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name in some containers
        return None
