"""Command-line entry point:  python -m qbmigrate <command> ..."""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from . import sources
from .config import Config


def _load_invoices(path: Path, negate: bool):
    invoices, warnings = sources.read_invoices(path, negate_amounts=negate)
    if invoices and sum(1 for i in invoices if i.total < 0) > len(invoices) / 2:
        print("  WARNING: most invoices total below zero. Your report probably shows income as "
              "credits; re-run with --negate-amounts.")
    return invoices, warnings


def cmd_validate(args) -> int:
    """Parse the exports offline and report problems before touching QBO."""
    problems = 0
    cust_names: set[str] = set()
    item_names: dict[str, str | None] = {}
    if args.customers:
        custs = sources.read_customers(Path(args.customers))
        cust_names = {c.full_name for c in custs}
        orphans = [c.full_name for c in custs if c.parent_full_name and c.parent_full_name not in cust_names]
        print(f"Customers: {len(custs)} ({sum(1 for c in custs if c.parent_full_name)} jobs)")
        for o in orphans:
            print(f"  job without parent row: {o}")
        problems += len(orphans)
        from .migrators import pick_email
        bad_email = [c.full_name for c in custs if c.fields.get("email") and not pick_email(c.fields["email"])[0]]
        if bad_email:
            print(f"  {len(bad_email)} customer(s) with an invalid email (will be migrated without email):")
            for n in bad_email:
                print(f"    {n}")
    if args.items:
        items = sources.read_items(Path(args.items))
        item_names = {i.full_name: i.qbo_type for i in items}
        print(f"Items: {len(items)}")
        for (qbd, qbo), n in sorted(Counter((i.qbd_type or "(blank)", i.qbo_type or "SKIP")
                                            for i in items).items()):
            print(f"  {qbd:<22} -> {qbo:<13} {n}")
    if args.invoices:
        invs, warnings = _load_invoices(Path(args.invoices), args.negate_amounts)
        total = sum(i.total for i in invs)
        print(f"Invoices: {len(invs)}  lines: {sum(len(i.lines) for i in invs)}  total: {total:,.2f}")
        for w in warnings:
            print(f"  {w}")
        if cust_names:
            unknown = sorted({i.customer for i in invs} - cust_names)
            for u in unknown:
                print(f"  invoice customer not in customer file: {u}")
            problems += len(unknown)
        if item_names:
            unknown = sorted({l.item for i in invs for l in i.lines} - set(item_names))
            for u in unknown:
                print(f"  invoice item not in item file: {u}")
            problems += len(unknown)
    print("OK" if not problems else f"{problems} problem(s) found")
    return 1 if problems else 0


def _session():
    from .auth import TokenManager
    from .client import QBOClient
    from .migrators import Migrator
    from .state import State

    cfg = Config.from_env()
    tokens = TokenManager(cfg)
    client = QBOClient(cfg, tokens)
    state = State(cfg.state_dir, tokens.realm_id)
    return cfg, client, state, Migrator(client, cfg, state)


def cmd_auth(args) -> int:
    from .auth import authorize
    authorize(Config.from_env())
    return 0


def cmd_check(args) -> int:
    cfg, client, state, m = _session()
    info = client.company_info()
    prefs = client.preferences()
    print(f"Connected to: {info.get('CompanyName')} ({cfg.environment}, realmId {client.tokens.realm_id})")
    print(f"  Custom transaction numbers: {prefs.get('SalesFormsPrefs', {}).get('CustomTxnNumbers')}")
    print(f"  Inventory tracking:         {prefs.get('ProductAndServicesPrefs', {}).get('QuantityOnHand')}")
    accts = m.accounts()
    for label, name in (("income", cfg.income_account), ("COGS", cfg.expense_account),
                        ("inventory asset", cfg.asset_account)):
        print(f"  Default {label} account {name!r}: {'found' if name.lower() in accts else 'MISSING'}")
    state.close()
    return 0


def _run(fn) -> int:
    cfg, client, state, m = _session()
    try:
        fn(m)
    finally:
        state.close()
    print("  " + ", ".join(f"{k}: {v}" for k, v in sorted(m.counts.items())) if m.counts else "  nothing to do")
    print(f"  Report: {state.report_path}")
    return 1 if m.counts.get("failed") else 0


def cmd_customers(args) -> int:
    recs = sources.read_customers(Path(args.file))
    print(f"Migrating {len(recs)} customers...")
    return _run(lambda m: m.migrate_customers(recs))


def cmd_items(args) -> int:
    recs = sources.read_items(Path(args.file))
    print(f"Migrating {len(recs)} items...")
    return _run(lambda m: m.migrate_items(recs, args.inventory_start_date))


def cmd_invoices(args) -> int:
    recs, warnings = _load_invoices(Path(args.file), args.negate_amounts)
    for w in warnings:
        print(f"  {w}")
    print(f"Migrating {len(recs)} invoices...")
    return _run(lambda m: m.migrate_invoices(recs, args.limit))


def cmd_finalize(args) -> int:
    print("Marking records that were inactive in QuickBooks Desktop as inactive...")
    return _run(lambda m: m.deactivate_inactive())


def cmd_all(args) -> int:
    custs = sources.read_customers(Path(args.customers))
    items = sources.read_items(Path(args.items))
    invs, warnings = _load_invoices(Path(args.invoices), args.negate_amounts)
    for w in warnings:
        print(f"  {w}")

    def go(m):
        print(f"Customers ({len(custs)})...")
        m.migrate_customers(custs)
        print(f"Items ({len(items)})...")
        m.migrate_items(items, args.inventory_start_date)
        print(f"Invoices ({len(invs)})...")
        m.migrate_invoices(invs)
        print("Deactivating records that were inactive in QBD...")
        m.deactivate_inactive()
    return _run(go)


def main() -> int:
    p = argparse.ArgumentParser(prog="qbmigrate",
                                description="Migrate QuickBooks Desktop exports into QuickBooks Online.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("auth", help="connect to a QuickBooks Online company (opens a browser)")
    s.set_defaults(fn=cmd_auth)
    s = sub.add_parser("check", help="verify the connection and QBO settings the migration relies on")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("validate", help="parse the export files offline and report problems")
    s.add_argument("--customers"); s.add_argument("--items"); s.add_argument("--invoices")
    s.add_argument("--negate-amounts", action="store_true")
    s.set_defaults(fn=cmd_validate)

    s = sub.add_parser("customers", help="migrate customers and jobs")
    s.add_argument("file"); s.set_defaults(fn=cmd_customers)

    s = sub.add_parser("items", help="migrate products and services")
    s.add_argument("file")
    s.add_argument("--inventory-start-date", help="YYYY-MM-DD as-of date for inventory quantities (default: today)")
    s.set_defaults(fn=cmd_items)

    s = sub.add_parser("invoices", help="migrate invoices (run customers and items first)")
    s.add_argument("file")
    s.add_argument("--negate-amounts", action="store_true",
                   help="flip line amount signs (for reports that show income as negative)")
    s.add_argument("--limit", type=int, help="create at most N invoices (useful for a trial run)")
    s.set_defaults(fn=cmd_invoices)

    s = sub.add_parser("finalize", help="mark QBD-inactive customers/items inactive in QBO")
    s.set_defaults(fn=cmd_finalize)

    s = sub.add_parser("all", help="customers, items, invoices, then finalize")
    s.add_argument("--customers", required=True); s.add_argument("--items", required=True)
    s.add_argument("--invoices", required=True)
    s.add_argument("--negate-amounts", action="store_true")
    s.add_argument("--inventory-start-date")
    s.set_defaults(fn=cmd_all)

    args = p.parse_args()
    try:
        return args.fn(args)
    except sources.SourceError as e:
        print(f"Input error: {e}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
