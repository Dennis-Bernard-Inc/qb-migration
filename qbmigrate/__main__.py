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


def _print_merges(merges, requested: bool) -> None:
    if not requested:
        return
    if not merges:
        print("  No accounts share a name; nothing was merged.")
        return
    print(f"  Merged {len(merges)} account name(s) used more than once (the account most "
          "items use is kept, with its type; items.csv points at it):")
    for m in merges:
        print(f"    {m.kept} ({m.kept_type}, {m.kept_items} item(s)) kept; merged in:")
        for name, kind, n in m.merged:
            print(f"      {name} ({kind}, {n} item(s))")


def cmd_extract(args) -> int:
    """Pull the chart of accounts, customers, items and invoices out of QuickBooks Desktop
    into CSV files."""
    from .extract import Filter, extract, extract_accounts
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
    print("  accounts:  the whole chart of accounts")
    if args.merge_duplicate_accounts:
        print("  merging accounts that share a name into the one the most items use")
    if args.accounts_only:
        print("  (accounts only: customers.csv and invoices.csv are left as they are"
              + ("; items.csv only gets the merged account names)"
                 if args.merge_duplicate_accounts else ", and so is items.csv)"))
    else:
        print(f"  customers: {filters['customers'].describe('created')}")
        print(f"  items:     {filters['items'].describe('created')}"
              + (f"; Date Created written as {args.items_overwrite_date}"
                 if args.items_overwrite_date else ""))
        print(f"  invoices:  {args.invoices}, {filters['invoices'].describe('dated')}")
    print(f"Connecting to QuickBooks Desktop ({args.company_file or 'the company file open now'})...")
    qb = QuickBooksDesktop(args.company_file or "", mode, args.qbxml_version)
    try:
        with qb:
            print(f"  connected (qbXML {qb.version})")
            if args.accounts_only:
                res = extract_accounts(qb, out, progress=lambda m: print("  " + m),
                                       merge_duplicates=args.merge_duplicate_accounts)
                print(f"Wrote to {out}:")
                print(f"  accounts.csv   {res.accounts} accounts")
                if res.items:
                    print(f"  items.csv      {res.items} items, account names updated")
                _print_merges(res.merges, args.merge_duplicate_accounts)
                print("Next: python -m qbmigrate validate, then accounts (after auth)")
                return 0
            res = extract(qb, out, filters["customers"], filters["items"], filters["invoices"],
                          paid, progress=lambda m: print("  " + m),
                          items_overwrite_date=args.items_overwrite_date,
                          merge_duplicates=args.merge_duplicate_accounts)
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
    print(f"  accounts.csv   {res.accounts} accounts")
    print(f"  customers.csv  {res.customers} customers and jobs")
    print(f"  items.csv      {res.items} items")
    print(f"  invoices.csv   {res.invoices} invoices, {res.invoice_lines} lines")
    if res.invoices_without_number:
        print(f"  note: {res.invoices_without_number} invoice(s) have no invoice number in QBD; "
              "they migrate with a QBO-assigned number")
    if res.invoices_without_lines:
        print(f"  note: {res.invoices_without_lines} invoice(s) have no item lines and will be skipped")
    if res.invalid_chars_removed:
        print(f"  note: removed {res.invalid_chars_removed} invalid control character(s) from the "
              "QuickBooks data (usually pasted into notes or addresses); the rest of each field is kept")
    _print_merges(res.merges, args.merge_duplicate_accounts)
    gaps = []
    if res.invoices_missing_customer:
        gaps.append(f"{res.invoices_missing_customer} invoice(s) are for customers")
    if res.invoices_missing_item:
        gaps.append(f"{res.invoices_missing_item} invoice(s) use items")
    if gaps:
        print(f"  WARNING: {' and '.join(gaps)} left out by your customer/item filters; those "
              "invoices will fail to migrate. Widen the customer/item filters, or run "
              "`python -m qbmigrate validate` to list them.")
    print("Next: python -m qbmigrate validate")
    return 0


def _check_accounts(accts) -> int:
    """Print what `accounts` would do with each account and list problems. Returns the
    number of problems (records the `accounts` command would fail on)."""
    by_name = {a.full_name.lower(): a for a in accts}
    print(f"Accounts: {len(accts)} ({sum(1 for a in accts if a.parent_full_name)} sub-accounts)")
    for (qbd, qbo), n in sorted(Counter(
            (a.qbd_type or "(blank)",
             a.qbo_type[0] if a.qbo_type else
             ("SKIP" if sources._norm(a.qbd_type) in sources.ACCOUNT_TYPE_MAP else "UNKNOWN"))
            for a in accts).items()):
        print(f"  {qbd:<24} -> {qbo:<24} {n}")
    problems = 0

    def report(title: str, rows: list[str], is_problem: bool) -> None:
        nonlocal problems
        if rows:
            print(f"  {title}:")
            for r in rows:
                print(f"    {r}")
            if is_problem:
                problems += len(rows)

    report("unknown account type (the account will fail)",
           [f"{a.full_name} ({a.qbd_type or 'blank'})" for a in accts
            if sources._norm(a.qbd_type) not in sources.ACCOUNT_TYPE_MAP], True)
    report("sub-account without its parent in the file (fails unless the parent is already in QBO)",
           [a.full_name for a in accts
            if a.parent_full_name and a.parent_full_name.lower() not in by_name], True)
    mismatched = []
    for a in accts:
        parent = by_name.get((a.parent_full_name or "").lower())
        if parent and a.qbo_type and parent.qbo_type and a.qbo_type[0] != parent.qbo_type[0]:
            mismatched.append(f"{a.full_name} ({a.qbd_type}) under {parent.full_name} "
                              f"({parent.qbd_type})")
    report("sub-account of a different type than its parent (QBO rejects these)", mismatched, True)
    seen: Counter = Counter(a.full_name.lower() for a in accts)
    report("listed more than once (only the first is used)",
           sorted({a.full_name for a in accts if seen[a.full_name.lower()] > 1}), False)
    numbers: dict[str, list[str]] = {}
    for a in accts:
        num = (a.fields.get("number") or "").strip()
        if num and a.qbo_type:
            numbers.setdefault(num, []).append(a.full_name)
    report("account number used more than once (later ones are created without a number)",
           [f"{n}: {', '.join(names)}" for n, names in sorted(numbers.items()) if len(names) > 1],
           False)
    report("renamed in QBO (names are limited to 100 characters, no double quotes)",
           [a.full_name for a in accts if a.qbo_type and
            (len(a.parts[-1]) > 100 or '"' in a.parts[-1])], False)
    return problems


def cmd_validate(args) -> int:
    """Parse the exports offline and report problems before touching QBO."""
    problems = 0
    if not (args.customers or args.items or args.invoices or args.accounts):
        args.customers, args.items, args.invoices = (str(_file(None, n)) for n in
                                                     ("customers.csv", "items.csv", "invoices.csv"))
        if _file(None, "accounts.csv").is_file():   # optional: older extracts don't have it
            args.accounts = str(_file(None, "accounts.csv"))
        print(f"Checking files in {default_extract_dir()}")
    acct_names: set[str] = set()
    if args.accounts:
        accts = sources.read_accounts(Path(args.accounts))
        acct_names = {a.full_name.lower() for a in accts}
        problems += _check_accounts(accts)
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
        if acct_names:
            missing = sorted({(i.fields.get(c) or "").strip() for i in items if i.qbo_type
                              for c in ("account", "cogs_account", "asset_account")}
                             - {""}, key=str.lower)
            missing = [m for m in missing if m.lower() not in acct_names]
            if missing:
                print(f"  {len(missing)} account(s) used by items are not in the accounts file "
                      "(fine if they already exist in QBO):")
                for m in missing:
                    print(f"    {m}")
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


def cmd_accounts(args) -> int:
    recs = sources.read_accounts(_file(args.file, "accounts.csv"))
    items = None
    items_path = _file(args.items, "items.csv")
    if items_path.is_file():
        items = sources.read_items(items_path)
    elif not args.all:
        print(f"File not found: {items_path}\n"
              "Without items.csv there is no way to tell which accounts the items use. "
              "Pass --items PATH, or --all to create the whole chart of accounts.")
        return 2
    if args.all:
        print(f"Creating the accounts in accounts.csv ({len(recs)}) that QBO doesn't have...")
    else:
        print(f"Creating the accounts that items.csv uses, from accounts.csv ({len(recs)} "
              "accounts), that QBO doesn't have...")
    return _run(lambda m: m.migrate_accounts(recs, items, everything=args.all))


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

    accts_path = _file(args.accounts, "accounts.csv")
    accts = sources.read_accounts(accts_path) if accts_path.is_file() else None
    if accts is None:
        print(f"  note: no {accts_path.name}; accounts the items use must already exist in QBO")

    def go(m):
        if accts is not None:
            print(f"Accounts used by items ({len(accts)} in accounts.csv)...")
            m.migrate_accounts(accts, items)
        print(f"Customers ({len(custs)})...")
        m.migrate_customers(custs)
        print(f"Items ({len(items)})...")
        m.migrate_items(items, args.inventory_start_date)
        print(f"Invoices ({len(invs)})...")
        m.migrate_invoices(invs)
        print("Deactivating records that were inactive in QBD...")
        m.deactivate_inactive()
    return _run(go)


PROG = "python -m qbmigrate"

# One-line description of each command, in workflow order. Used for the main
# help screen and as each command's own description.
COMMANDS = {
    "extract": "Pull the chart of accounts, customers, items and invoices from QuickBooks "
               "Desktop into CSV files in the exports folder (Windows, with QuickBooks "
               "Desktop open).",
    "validate": "Check the CSV files offline and list problems before migrating.",
    "auth": "Sign in to QuickBooks Online and choose the company to migrate into "
            "(opens a browser).",
    "check": "Show the connected company and the QuickBooks Online settings the migration "
             "relies on.",
    "accounts": "Create the accounts that items use (or, with --all, the whole chart of "
                "accounts) where QuickBooks Online doesn't have them yet.",
    "customers": "Migrate customers and jobs.",
    "items": "Migrate products and services.",
    "invoices": "Migrate invoices (run customers and items first).",
    "finalize": "Mark customers, items and accounts that were inactive in QuickBooks "
                "Desktop as inactive in QuickBooks Online.",
    "all": "Run accounts, customers, items, invoices and finalize in one go.",
}

STEPS = [
    ("1. On the QuickBooks Desktop computer", ["extract"]),
    ("2. Check the extracted files", ["validate"]),
    ("3. Connect to QuickBooks Online", ["auth", "check"]),
    ("4. Migrate, in this order", ["accounts", "customers", "items", "invoices", "finalize",
                                   "all"]),
]


def main_help() -> str:
    import textwrap
    lines = [
        "DB Pro Accounting Migration: QuickBooks Desktop Enterprise to QuickBooks Online",
        "",
        f"usage: {PROG} <command> [options]",
        f"       {PROG} <command> -h      show all options for one command",
        f"       {PROG} -h | --help       show this list",
        "",
        "Commands:",
    ]
    for title, names in STEPS:
        lines.append(f"  {title}")
        for name in names:
            wrapped = textwrap.wrap(COMMANDS[name], width=64)
            lines.append(f"    {name:<11}{wrapped[0]}")
            lines.extend(f"    {'':<11}{more}" for more in wrapped[1:])
        lines.append("")
    lines += [
        "Common options:",
        "  extract    --invoices all|open|paid   --limit N   --accounts-only",
        "             --merge-duplicate-accounts",
        "             --customers-from / --customers-to / --customers-limit",
        "             --items-from / --items-to / --items-limit / --items-overwrite-date",
        "             --invoices-from / --invoices-to / --invoices-limit",
        "  accounts   --all (whole chart of accounts, not just the ones items use)",
        "  invoices   --limit N (trial run)      --negate-amounts",
        "",
        "Files:",
        "  CSV files are read from and written to the exports folder in the application",
        "  folder. Progress and a report of every action are kept in",
        "  migration_state\\<company id>\\. Settings and credentials go in .env.",
        "",
        "Examples:",
        f"  {PROG} extract --invoices open",
        f"  {PROG} extract --limit 25",
        f"  {PROG} extract --accounts-only",
        f"  {PROG} validate",
        f"  {PROG} accounts",
        f"  {PROG} invoices --limit 5",
        f"  {PROG} extract -h",
    ]
    return "\n".join(lines) + "\n"


class _Parser(argparse.ArgumentParser):
    """Top-level parser whose -h/--help shows the grouped command list."""
    def format_help(self) -> str:
        return main_help()


def main() -> int:
    p = _Parser(prog=PROG, usage=f"{PROG} <command> [options]")
    # Commands use the standard parser, so `<command> -h` shows that command's own options.
    sub = p.add_subparsers(dest="cmd", metavar="<command>", title="commands", prog=PROG,
                           parser_class=argparse.ArgumentParser)

    def command(name: str, **kw):
        return sub.add_parser(name, help=COMMANDS[name], description=COMMANDS[name], **kw)

    s = command("auth")
    s.set_defaults(fn=cmd_auth)
    s = command("check")
    s.set_defaults(fn=cmd_check)

    s = command("extract")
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
        if name == "items":
            g.add_argument("--items-overwrite-date", type=_iso_date,
                           help="write this date as Date Created for every item in items.csv, "
                                "instead of the QuickBooks creation date (YYYY-MM-DD or MM/DD/YYYY). "
                                "Items only; --items-from/--items-to still use the real date")
    s.add_argument("--accounts-only", action="store_true",
                   help="write only accounts.csv and leave the other CSV files as they are")
    s.add_argument("--merge-duplicate-accounts", action="store_true",
                   help="merge accounts that have the same name (under any parent) into the "
                        "one the most items use, keeping its name and type, and point the "
                        "items in items.csv at it. With --accounts-only, the existing "
                        "items.csv is updated")
    s.add_argument("--mode", choices=["any", "single", "multi"], default="any",
                   help="company file open mode (default: whatever is already open)")
    s.add_argument("--qbxml-version", help="force a qbXML version, e.g. 13.0 (default: newest supported)")
    s.set_defaults(fn=cmd_extract)

    s = command("validate")
    s.add_argument("--accounts", help="default: exports\\accounts.csv in the application folder, "
                                      "if it exists")
    s.add_argument("--customers", help="default: exports\\customers.csv in the application folder")
    s.add_argument("--items", help="default: exports\\items.csv in the application folder")
    s.add_argument("--invoices", help="default: exports\\invoices.csv in the application folder")
    s.add_argument("--negate-amounts", action="store_true",
                   help="flip invoice line amount signs (for reports that show income as negative)")
    s.set_defaults(fn=cmd_validate)

    s = command("accounts")
    s.add_argument("file", nargs="?", help="default: exports\\accounts.csv in the application folder")
    s.add_argument("--items", help="items file whose accounts are created "
                                   "(default: exports\\items.csv in the application folder)")
    s.add_argument("--all", action="store_true",
                   help="create every account in accounts.csv, not only the ones items use")
    s.set_defaults(fn=cmd_accounts)

    s = command("customers")
    s.add_argument("file", nargs="?", help="default: exports\\customers.csv in the application folder")
    s.set_defaults(fn=cmd_customers)

    s = command("items")
    s.add_argument("file", nargs="?", help="default: exports\\items.csv in the application folder")
    s.add_argument("--inventory-start-date", help="YYYY-MM-DD as-of date for inventory quantities (default: today)")
    s.set_defaults(fn=cmd_items)

    s = command("invoices")
    s.add_argument("file", nargs="?", help="default: exports\\invoices.csv in the application folder")
    s.add_argument("--negate-amounts", action="store_true",
                   help="flip line amount signs (for reports that show income as negative)")
    s.add_argument("--limit", type=int, help="create at most N invoices (useful for a trial run)")
    s.set_defaults(fn=cmd_invoices)

    s = command("finalize")
    s.set_defaults(fn=cmd_finalize)

    s = command("all")
    s.add_argument("--accounts", help="default: exports\\accounts.csv in the application folder")
    s.add_argument("--customers", help="default: exports\\customers.csv in the application folder")
    s.add_argument("--items", help="default: exports\\items.csv in the application folder")
    s.add_argument("--invoices", help="default: exports\\invoices.csv in the application folder")
    s.add_argument("--negate-amounts", action="store_true",
                   help="flip invoice line amount signs (for reports that show income as negative)")
    s.add_argument("--inventory-start-date",
                   help="YYYY-MM-DD as-of date for inventory quantities (default: today)")
    s.set_defaults(fn=cmd_all)

    args = p.parse_args()
    if not args.cmd:                      # no command given: show the command list
        print(main_help(), end="")
        return 0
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
