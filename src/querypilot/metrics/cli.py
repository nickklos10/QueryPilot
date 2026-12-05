"""`querypilot metrics`: list and check configured metrics, draft new ones."""
from __future__ import annotations

import argparse
from pathlib import Path


def add_metrics_parser(subparsers) -> None:
    from querypilot.quickstart import add_connection_args

    parser = subparsers.add_parser("metrics", help="Named metrics the model can choose instead of writing SQL.")
    sub = parser.add_subparsers(dest="metrics_command", required=True)

    listing = sub.add_parser("list", help="List the metrics in querypilot.yaml and check that each compiles.")
    add_connection_args(listing, generator=False)

    init = sub.add_parser(
        "init", help="Draft metric definitions from the verified store's most frequent aggregations."
    )
    init.add_argument("--store", default=None, help="Verified query file (default: verified.path, else .querypilot/verified.db).")
    init.add_argument("--output", default=None, help="Write the draft here instead of printing it.")
    init.add_argument("--limit", type=int, default=10, help="Most metrics to draft (default 10).")
    add_connection_args(init, generator=False)


def run_metrics(args: argparse.Namespace) -> int:
    if args.metrics_command == "list":
        return _list(args)
    if args.metrics_command == "init":
        return _init(args)
    raise SystemExit(f"Unknown metrics subcommand: {args.metrics_command}")


def _list(args: argparse.Namespace) -> int:
    from querypilot.metrics.compiler import MetricError
    from querypilot.verified.cli import _connect

    qp = _connect(args)
    if not qp.metrics:
        print("No metrics configured. Add a metrics: section to querypilot.yaml "
              "(or draft one with `querypilot metrics init`).")
        return 0
    visible = {metric.name for metric in qp.visible_metrics()}
    failures = 0
    for name, definition in qp.metrics.items():
        if name not in visible:
            status = "hidden (reads a table the access policy hides)"
        else:
            try:
                qp.compile_metric({"name": name})
                for dimension in definition.dimensions:
                    qp.compile_metric({"name": name, "dimensions": [dimension]})
                if definition.time_dimension:
                    qp.compile_metric({"name": name, "time_grain": "month"})
            except MetricError as exc:
                failures += 1
                status = f"error: {exc}"
            else:
                status = "ok"
        dims = ", ".join(definition.dimensions) or "-"
        print(f"{name}: {status}\n  {definition.description or '(no description)'}\n  dimensions: {dims}")
    return 1 if failures else 0


def _init(args: argparse.Namespace) -> int:
    from querypilot.metrics.draft import draft_metrics, render_yaml
    from querypilot.verified.cli import _connect, _store_path
    from querypilot.verified.store import APPROVED, VerifiedStore

    path = _store_path(args)
    if not path.is_file():
        raise SystemExit(f"Verified query store not found: {path}. Add entries with `querypilot verified add`.")
    store = VerifiedStore(path)
    try:
        entries = store.entries(APPROVED)
    finally:
        store.close()
    schema = _connect(args).get_schema()
    drafts = draft_metrics(entries, schema, limit=args.limit)
    text = render_yaml(drafts, source_count=len(entries))
    if args.output:
        Path(args.output).write_text(text)
        print(f"Wrote {len(drafts)} draft metrics to {args.output}; review them before use.")
    else:
        print(text, end="")
    return 0
