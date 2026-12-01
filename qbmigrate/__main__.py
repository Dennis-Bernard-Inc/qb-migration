"""Command-line entry point:  python -m qbmigrate <command> ..."""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from . import sources
from .config import Config
from .extract import default_extract_dir


def _file(arg: str | None, name: str) -> Path:
    """Use the given path, or fall back to the app's exports folder."""
    return Path(arg) if arg else default_extract_dir() / name


def _load_invoices(path: Path, negate: bool):
    invoices, warnings = sources.read_invoices(path, negate_amounts=negate)
    if invoices and sum(1 for i in invoices if i.total < 0) > len(invoices) / 2:
        print("  WARNING: most invoices total below zero. Your report probably shows income as "
              "credits; re-run with --negate-amounts.")
    return invoices, warnings


def _iso_date(value: str) -> str:
    """Accept YYYY-MM-DD or MM/DD/YYYY; return YYYY-MM-DD (what qbXML expects)."""
    from datetime import datetime
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD or MM/DD/YYYY, got {value!r}")


def _positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError(f"expected a whole number of 1 or more, got {value!r}")
    return n


def cmd_extract(args) -> int:
    """Pull customers, items and invoices out of QuickBooks Desktop into CSV files."""
    from .extract import Filter, extract
    from .qbsdk import OPEN_DO_NOT_CARE, OPEN_MULTI_USER, OPEN_SINGLE_USER, QuickBooksDesktop, SDKError

    out = Path(args.output_dir) if args.output_dir else default_extract_dir()
    mode = {"any": OPEN_DO_NOT_CARE, "single": OPEN_SINGLE_USER, "multi": OPEN_MULTI_USER}[args.mode]
    paid = {"all": "All", "open": "NotPaidOnly", "paid": "PaidOnly"}[args.invoices]
    filters = {}
    for name in ("customers", "items", "invoices"):
        start, end = getattr(args, f"{name}_from"), getattr(args, f"{name}_to")
        if start and end and start > end:
            print(f"--{name}-from {start} is after --{name}-to {end}.")
            return 2
        limit = getattr(args, f"{name}_limit") or args.limit
        filters[name] = Filter(start, end, limit)
    print("Extracting:")
    print(f"  customers: {filters['customers'].describe('created')}")
    print(f"  items:     with an MPN only, {filters['items'].describe('created')}")
    print(f"  invoices:  {args.invoices}, {filters['invoices'].describe('dated')}")
    print(f"Connecting to QuickBooks Desktop ({args.company_file or 'the company file open now'})...")
    qb = QuickBooksDesktop(args.company_file or "", mode, args.qbxml_version)
    try:
        with qb:
            print(f"  connected (qbXML {qb.version})")
            res = extract(qb, out, filters["customers"], filters["items"], filters["invoices"],
                          paid, progress=lambda m: print("  " + m))
    except SDKError as e:
        print(f"QuickBooks Desktop error: {e}")
        if qb.last_request and e.request_rejected:
            # The request holds only query settings (dates, filters), no company data.
            out.mkdir(parents=True, exist_ok=True)
            dump = out / "failed_request.xml"
            dump.write_text(qb.last_request, encoding="utf-8")
            print(f"  The {qb.last_request_name} request that failed was saved to {dump}")
        if e.parse_error and not args.qbxml_version:
            print("  Try again with an older qbXML version, e.g.:  "
                  "python -m qbmigrate extract --qbxml-version 13.0")
        return 1
    print(f"Wrote to {out}:")
    print(f"  customers.csv  {res.customers} customers and jobs")
    print(f"  items.csv      {res.items} items with an MPN "
          f"({res.items_without_mpn} without an MPN left out)")
    print(f"  invoices.csv   {res.invoices} invoices, {res.invoice_lines} lines")
    if res.invoices_without_number:
        print(f"  note: {res.invoices_without_number} invoice(s) have no invoice number in QBD; "
              "they migrate with a QBO-assigned number")
    if res.invoices_without_lines:
        print(f"  note: {res.invoices_without_lines} invoice(s) have no item lines and will be skipped")
    if res.invalid_chars_removed:
        print(f"  note: removed {res.invalid_chars_removed} invalid control character(s) from the "
              "QuickBooks data (usually pasted into notes or addresses); the rest of each field is kept")
    gaps = []
    if res.invoices_missing_customer:
        gaps.append(f"{res.invoices_missing_customer} invoice(s) are for customers")
    if res.invoices_missing_item:
        gaps.append(f"{res.invoices_missing_item} invoice(s) use items")
    if gaps:
        print(f"  WARNING: {' and '.join(gaps)} that were not extracted (filtered out, or items "
              "without an MPN); those invoices will fail to migrate. Run "
              "`python -m qbmigrate validate` to list them.")
    print("Next: python -m qbmigrate validate")
    return 0


def cmd_validate(args) -> int:
    """Parse the exports offline and report problems before touching QBO."""
    problems = 0
    if not (args.customers or args.items or args.invoices):
        args.customers, args.items, args.invoices = (str(_file(None, n)) for n in
                                                     ("customers.csv", "items.csv", "invoices.csv"))
        print(f"Checking files in {default_extract_dir()}")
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
    recs = sources.read_customers(_file(args.file, "customers.csv"))
    print(f"Migrating {len(recs)} customers...")
    return _run(lambda m: m.migrate_customers(recs))


def cmd_items(args) -> int:
    recs = sources.read_items(_file(args.file, "items.csv"))
    print(f"Migrating {len(recs)} items...")
    return _run(lambda m: m.migrate_items(recs, args.inventory_start_date))


def cmd_invoices(args) -> int:
    recs, warnings = _load_invoices(_file(args.file, "invoices.csv"), args.negate_amounts)
    for w in warnings:
        print(f"  {w}")
    print(f"Migrating {len(recs)} invoices...")
    return _run(lambda m: m.migrate_invoices(recs, args.limit))


def cmd_finalize(args) -> int:
    print("Marking records that were inactive in QuickBooks Desktop as inactive...")
    return _run(lambda m: m.deactivate_inactive())


def cmd_all(args) -> int:
    custs = sources.read_customers(_file(args.customers, "customers.csv"))
    items = sources.read_items(_file(args.items, "items.csv"))
    invs, warnings = _load_invoices(_file(args.invoices, "invoices.csv"), args.negate_amounts)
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

    s = sub.add_parser("extract", help="pull customers, items and invoices from QuickBooks Desktop "
                                       "(Windows, via the QuickBooks SDK) into CSV files")
    s.add_argument("--output-dir", help="default: the exports folder in the application folder")
    s.add_argument("--company-file", help="full path to the .qbw file (default: the one open in QuickBooks)")
    s.add_argument("--invoices", choices=["all", "open", "paid"], default="all",
                   help="which invoices to extract by paid status (default: all)")
    s.add_argument("--limit", type=_positive_int,
                   help="extract at most N records from each list (overridden by the per-file limits)")
    for name, what in (("customers", "customers/jobs created"), ("items", "items created"),
                       ("invoices", "invoices dated")):
        g = s.add_argument_group(f"{name}.csv")
        extra = ("--from-date",) if name == "invoices" else ()
        g.add_argument(f"--{name}-from", *extra, type=_iso_date, dest=f"{name}_from",
                       help=f"only {what} on/after this date (YYYY-MM-DD or MM/DD/YYYY)")
        extra = ("--to-date",) if name == "invoices" else ()
        g.add_argument(f"--{name}-to", *extra, type=_iso_date, dest=f"{name}_to",
                       help=f"only {what} on/before this date")
        g.add_argument(f"--{name}-limit", type=_positive_int, dest=f"{name}_limit",
                       help="at most N " + ("invoices (not lines)" if name == "invoices" else name))
    s.add_argument("--mode", choices=["any", "single", "multi"], default="any",
                   help="company file open mode (default: whatever is already open)")
    s.add_argument("--qbxml-version", help="force a qbXML version, e.g. 13.0 (default: newest supported)")
    s.set_defaults(fn=cmd_extract)

    s = sub.add_parser("validate", help="parse the export files offline and report problems")
    s.add_argument("--customers"); s.add_argument("--items"); s.add_argument("--invoices")
    s.add_argument("--negate-amounts", action="store_true")
    s.set_defaults(fn=cmd_validate)

    s = sub.add_parser("customers", help="migrate customers and jobs")
    s.add_argument("file", nargs="?", help="default: exports\\customers.csv in the application folder")
    s.set_defaults(fn=cmd_customers)

    s = sub.add_parser("items", help="migrate products and services")
    s.add_argument("file", nargs="?", help="default: exports\\items.csv in the application folder")
    s.add_argument("--inventory-start-date", help="YYYY-MM-DD as-of date for inventory quantities (default: today)")
    s.set_defaults(fn=cmd_items)

    s = sub.add_parser("invoices", help="migrate invoices (run customers and items first)")
    s.add_argument("file", nargs="?", help="default: exports\\invoices.csv in the application folder")
    s.add_argument("--negate-amounts", action="store_true",
                   help="flip line amount signs (for reports that show income as negative)")
    s.add_argument("--limit", type=int, help="create at most N invoices (useful for a trial run)")
    s.set_defaults(fn=cmd_invoices)

    s = sub.add_parser("finalize", help="mark QBD-inactive customers/items inactive in QBO")
    s.set_defaults(fn=cmd_finalize)

    s = sub.add_parser("all", help="customers, items, invoices, then finalize")
    s.add_argument("--customers"); s.add_argument("--items"); s.add_argument("--invoices")
    s.add_argument("--negate-amounts", action="store_true")
    s.add_argument("--inventory-start-date")
    s.set_defaults(fn=cmd_all)

    args = p.parse_args()
    try:
        return args.fn(args)
    except sources.SourceError as e:
        print(f"Input error: {e}")
        return 2
    except FileNotFoundError as e:
        print(f"File not found: {e.filename}\n"
              "Run `python -m qbmigrate extract` on the QuickBooks Desktop computer first, "
              "or pass the path to your CSV file.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
