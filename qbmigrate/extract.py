"""Pull Customers, Items, Invoices and the chart of accounts out of QuickBooks Desktop
into CSV files.

The CSV headers match the QuickBooks Desktop export headers that
`qbmigrate.sources` already understands, so the files feed straight into
`validate`, `accounts`, `customers`, `items` and `invoices`.
"""
from __future__ import annotations

import csv
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .qbsdk import QuickBooksDesktop

EXTRACT_FOLDER = "exports"
# The application folder: the directory that contains the qbmigrate package.
APP_DIR = Path(__file__).resolve().parent.parent

CUSTOMER_HEADERS = [
    "Active Status", "Customer", "Company", "Mr./Ms./...", "First Name", "M.I.", "Last Name",
    "Main Phone", "Alt. Phone", "Mobile", "Fax", "Main Email", "Cc Email",
    "Bill to 1", "Bill to 2", "Bill to 3", "Bill to 4", "Bill to 5",
    "Bill to City", "Bill to State", "Bill to Zip", "Bill to Country",
    "Ship to 1", "Ship to 2", "Ship to 3", "Ship to 4", "Ship to 5",
    "Ship to City", "Ship to State", "Ship to Zip", "Ship to Country",
    "Terms", "Sales Tax Code", "Resale Num", "Account No.", "Customer Type", "Note",
    "Balance", "Balance Total", "Date Created", "Last Modified", "QBD ListID",
]

ITEM_HEADERS = [
    "Active Status", "Type", "Item", "Description", "Sales Tax Code", "Account",
    "COGS Account", "Asset Account", "Purchase Description", "Quantity On Hand", "Cost",
    "Price", "MPN", "Date Created", "Last Modified", "QBD ListID",
]

INVOICE_HEADERS = [
    "Type", "Date", "Num", "Name", "Memo", "Item", "Item Description", "Qty", "Sales Price",
    "Amount", "Sales Tax Code", "Due Date", "Terms", "P.O. #", "Ship Date",
    "Paid", "Open Balance", "Invoice Sales Tax", "QBD TxnID",
]

ACCOUNT_HEADERS = [
    "Active Status", "Account", "Type", "Accnt. #", "Description", "Parent",
    "Special Account Type", "Balance Total", "Date Created", "Last Modified", "QBD ListID",
    "Merged From",
]
ITEM_ACCOUNT_COLUMNS = ("Account", "COGS Account", "Asset Account")

# qbXML AccountType -> the name QuickBooks Desktop shows (as in the Account Listing report).
ACCOUNT_TYPES = {
    "AccountsPayable": "Accounts Payable",
    "AccountsReceivable": "Accounts Receivable",
    "Bank": "Bank",
    "CostOfGoodsSold": "Cost of Goods Sold",
    "CreditCard": "Credit Card",
    "Equity": "Equity",
    "Expense": "Expense",
    "FixedAsset": "Fixed Asset",
    "Income": "Income",
    "LongTermLiability": "Long Term Liability",
    "NonPosting": "Non-Posting",
    "OtherAsset": "Other Asset",
    "OtherCurrentAsset": "Other Current Asset",
    "OtherCurrentLiability": "Other Current Liability",
    "OtherExpense": "Other Expense",
    "OtherIncome": "Other Income",
}

ITEM_TYPES = {
    "ItemServiceRet": "Service",
    "ItemInventoryRet": "Inventory Part",
    "ItemInventoryAssemblyRet": "Inventory Assembly",
    "ItemNonInventoryRet": "Non-inventory Part",
    "ItemOtherChargeRet": "Other Charge",
    "ItemDiscountRet": "Discount",
    "ItemSalesTaxRet": "Sales Tax Item",
    "ItemSalesTaxGroupRet": "Sales Tax Group",
    "ItemSubtotalRet": "Subtotal",
    "ItemPaymentRet": "Payment",
    "ItemGroupRet": "Group",
    "ItemFixedAssetRet": "Fixed Asset",
}


def default_extract_dir() -> Path:
    """The `exports` folder inside the application folder (git-ignored).

    Resolved from the code's location, so it is the same folder whichever
    directory the command is run from.
    """
    return APP_DIR / EXTRACT_FOLDER


# --- small XML helpers ---------------------------------------------------------
def t(el: ET.Element | None, path: str) -> str:
    if el is None:
        return ""
    found = el.find(path)
    return (found.text or "").strip() if found is not None else ""


def ref(el: ET.Element | None, name: str) -> str:
    return t(el, f"{name}/FullName")


def stamp(el: ET.Element, path: str) -> str:
    """QuickBooks timestamps look like 2015-12-15T14:29:22-08:00. Write them as
    2015-12-15 14:29:22 (QuickBooks' local time) so Excel can sort them."""
    value = t(el, path)
    if len(value) >= 19 and value[10] == "T":
        return value[:10] + " " + value[11:19]
    return value


def active(el: ET.Element) -> str:
    return "Inactive" if t(el, "IsActive").lower() == "false" else "Active"


def addr(el: ET.Element | None, prefix: str) -> dict:
    out = {f"{prefix} {i}": t(el, f"Addr{i}") for i in range(1, 6)}
    out.update({f"{prefix} City": t(el, "City"), f"{prefix} State": t(el, "State"),
                f"{prefix} Zip": t(el, "PostalCode"), f"{prefix} Country": t(el, "Country")})
    return out


# --- record converters -----------------------------------------------------------
def customer_row(c: ET.Element) -> dict:
    contacts = {t(a, "ContactName").lower(): t(a, "ContactValue")
                for a in c.findall("AdditionalContactRef")}
    row = {
        "Active Status": active(c),
        "Customer": t(c, "FullName") or t(c, "Name"),
        "Company": t(c, "CompanyName"),
        "Mr./Ms./...": t(c, "Salutation"),
        "First Name": t(c, "FirstName"),
        "M.I.": t(c, "MiddleName"),
        "Last Name": t(c, "LastName"),
        "Main Phone": t(c, "Phone") or contacts.get("main phone", ""),
        "Alt. Phone": t(c, "AltPhone") or contacts.get("alt. phone", ""),
        "Mobile": contacts.get("mobile", ""),
        "Fax": t(c, "Fax") or contacts.get("fax", ""),
        "Main Email": t(c, "Email") or contacts.get("main email", ""),
        "Cc Email": t(c, "Cc") or contacts.get("cc email", ""),
        "Terms": ref(c, "TermsRef"),
        "Sales Tax Code": ref(c, "SalesTaxCodeRef"),
        "Resale Num": t(c, "ResaleNumber"),
        "Account No.": t(c, "AccountNumber"),
        "Customer Type": ref(c, "CustomerTypeRef"),
        "Note": t(c, "Notes"),
        "Balance": t(c, "Balance"),
        "Balance Total": t(c, "TotalBalance"),
        "Date Created": stamp(c, "TimeCreated"),
        "Last Modified": stamp(c, "TimeModified"),
        "QBD ListID": t(c, "ListID"),
    }
    row.update(addr(c.find("BillAddress"), "Bill to"))
    row.update(addr(c.find("ShipAddress"), "Ship to"))
    return row


def account_row(a: ET.Element) -> dict:
    kind = t(a, "AccountType")
    return {
        "Active Status": active(a),
        "Account": t(a, "FullName") or t(a, "Name"),
        "Type": ACCOUNT_TYPES.get(kind, kind),
        "Accnt. #": t(a, "AccountNumber"),
        "Description": t(a, "Desc"),
        "Parent": ref(a, "ParentRef"),
        "Special Account Type": t(a, "SpecialAccountType"),
        "Balance Total": t(a, "TotalBalance") or t(a, "Balance"),
        "Date Created": stamp(a, "TimeCreated"),
        "Last Modified": stamp(a, "TimeModified"),
        "QBD ListID": t(a, "ListID"),
    }


def item_row(i: ET.Element) -> dict:
    kind = ITEM_TYPES.get(i.tag, i.tag.replace("Ret", ""))
    sop, sap = i.find("SalesOrPurchase"), i.find("SalesAndPurchase")
    row = {
        "Active Status": active(i),
        "Type": kind,
        "Item": t(i, "FullName") or t(i, "Name"),
        "Sales Tax Code": ref(i, "SalesTaxCodeRef"),
        "MPN": t(i, "ManufacturerPartNumber"),
        "Date Created": stamp(i, "TimeCreated"),
        "Last Modified": stamp(i, "TimeModified"),
        "QBD ListID": t(i, "ListID"),
    }
    if sap is not None:          # service / non-inventory / other charge used for both
        row.update({"Description": t(sap, "SalesDesc"), "Price": t(sap, "SalesPrice"),
                    "Account": ref(sap, "IncomeAccountRef"),
                    "Purchase Description": t(sap, "PurchaseDesc"),
                    "Cost": t(sap, "PurchaseCost"), "COGS Account": ref(sap, "ExpenseAccountRef")})
    elif sop is not None:
        pct = t(sop, "PricePercent")
        row.update({"Description": t(sop, "Desc"),
                    "Price": f"{pct}%" if pct else t(sop, "Price"),
                    "Account": ref(sop, "AccountRef")})
    elif kind in ("Inventory Part", "Inventory Assembly"):
        row.update({"Description": t(i, "SalesDesc"), "Price": t(i, "SalesPrice"),
                    "Account": ref(i, "IncomeAccountRef"),
                    "Purchase Description": t(i, "PurchaseDesc"), "Cost": t(i, "PurchaseCost"),
                    "COGS Account": ref(i, "COGSAccountRef"),
                    "Asset Account": ref(i, "AssetAccountRef"),
                    "Quantity On Hand": t(i, "QuantityOnHand")})
    else:                        # discount, sales tax, subtotal, payment, group...
        pct = t(i, "DiscountRatePercent") or t(i, "TaxRate")
        row.update({"Description": t(i, "ItemDesc"),
                    "Price": f"{pct}%" if pct else t(i, "DiscountRate"),
                    "Account": ref(i, "AccountRef")})
    return row


def invoice_rows(inv: ET.Element) -> list[dict]:
    head = {
        "Type": "Invoice",
        "Date": t(inv, "TxnDate"),
        "Num": t(inv, "RefNumber"),
        "Name": ref(inv, "CustomerRef"),
        "Memo": t(inv, "Memo"),
        "Due Date": t(inv, "DueDate"),
        "Terms": ref(inv, "TermsRef"),
        "P.O. #": t(inv, "PONumber"),
        "Ship Date": t(inv, "ShipDate"),
        "Paid": "Yes" if t(inv, "IsPaid").lower() == "true" else "No",
        "Open Balance": t(inv, "BalanceRemaining"),
        "Invoice Sales Tax": t(inv, "SalesTaxTotal"),
        "QBD TxnID": t(inv, "TxnID"),
    }
    lines: list[ET.Element] = []
    for child in inv:
        if child.tag == "InvoiceLineRet":
            lines.append(child)
        elif child.tag == "InvoiceLineGroupRet":
            # A group's member lines carry the actual items and amounts.
            lines.extend(child.findall("InvoiceLineRet"))
    rows = []
    for ln in lines:
        item = ref(ln, "ItemRef")
        if not item:              # description-only line
            continue
        pct = t(ln, "RatePercent")
        rows.append({**head, "Item": item, "Item Description": t(ln, "Desc"),
                     "Qty": t(ln, "Quantity"), "Sales Price": f"{pct}%" if pct else t(ln, "Rate"),
                     "Amount": t(ln, "Amount"), "Sales Tax Code": ref(ln, "SalesTaxCodeRef")})
    return rows


# --- extraction ------------------------------------------------------------------
@dataclass
class Filter:
    """Which records to extract from one list. Dates are YYYY-MM-DD, inclusive.

    Customers and items are filtered on the date they were created in QuickBooks;
    invoices on the invoice date. `limit` caps the number of records (for invoices,
    the number of invoices, not lines). Empty values mean "no restriction".
    """
    from_date: str | None = None
    to_date: str | None = None
    limit: int | None = None

    @property
    def active(self) -> bool:
        return bool(self.from_date or self.to_date or self.limit)

    def describe(self, date_label: str) -> str:
        if self.from_date and self.to_date:
            text = f"{date_label} {self.from_date} through {self.to_date}"
        elif self.from_date:
            text = f"{date_label} on or after {self.from_date}"
        elif self.to_date:
            text = f"{date_label} on or before {self.to_date}"
        else:
            text = "all dates"
        return text + (f", first {self.limit}" if self.limit else "")

    def date_ok(self, date: str) -> bool:
        """`date` may be a full QuickBooks timestamp; only the date part is compared."""
        if not (self.from_date or self.to_date):
            return True
        day = (date or "")[:10]
        if not day:
            return False  # no date recorded: can't place it inside a range
        return (not self.from_date or day >= self.from_date) and \
               (not self.to_date or day <= self.to_date)


@dataclass
class Merge:
    """Accounts with the same name merged into the one that the most items use."""
    kept: str                     # full name of the account that is kept (after merging)
    kept_type: str
    kept_items: int
    merged: list[tuple[str, str, int]]   # (full name, type, items using it) of the others


def _leaf(full_name: str) -> str:
    return " ".join(full_name.split(":")[-1].split()).lower()


def merge_duplicate_accounts(accounts: list[dict], items: list[dict]
                             ) -> tuple[list[dict], list[dict], list[Merge]]:
    """Merge accounts that share a name (ignoring case and parent accounts) into one.

    In each group the account used by the most items supplies the name and type;
    ties go to the least nested account, then the first in QuickBooks' order. The
    others are dropped from the accounts and every item that used them is pointed
    at the kept account. Sub-accounts of a dropped account move under the kept one.
    Returns (accounts, items, merges); the inputs are not changed.
    """
    usage: dict[str, int] = {}
    for it in items:
        for name in {(it.get(c) or "").strip().lower() for c in ITEM_ACCOUNT_COLUMNS} - {""}:
            usage[name] = usage.get(name, 0) + 1

    groups: dict[str, list[tuple[int, dict]]] = {}
    for pos, a in enumerate(accounts):
        if a.get("Account"):
            groups.setdefault(_leaf(a["Account"]), []).append((pos, a))

    replaced: dict[str, str] = {}      # lower full name of dropped account -> kept full name
    found = []
    for members in groups.values():
        if len(members) < 2:
            continue
        ranked = sorted(members, key=lambda m: (-usage.get(m[1]["Account"].lower(), 0),
                                                m[1]["Account"].count(":"), m[0]))
        kept = ranked[0][1]
        for _, a in ranked[1:]:
            replaced[a["Account"].lower()] = kept["Account"]
        found.append((kept, [a for _, a in ranked[1:]]))

    def resolve(name: str) -> str:
        # Repeat, because the kept account can itself sit under a dropped parent.
        for _ in range(25):
            parts = name.split(":")
            for n in range(len(parts), 0, -1):
                target = replaced.get(":".join(parts[:n]).lower())
                if target is not None:
                    name = ":".join([target] + parts[n:])
                    break
            else:
                return name
        return name

    out_accounts, index = [], {}
    for a in accounts:
        full = a.get("Account", "")
        if full.lower() in replaced:
            continue
        new = dict(a, Account=resolve(full)) if full else dict(a)
        if new.get("Account"):
            new["Parent"] = ":".join(new["Account"].split(":")[:-1])
        index[full.lower()] = new
        out_accounts.append(new)

    merges = []
    for kept, dropped in found:
        row = index[kept["Account"].lower()]
        row["Merged From"] = "; ".join(a["Account"] for a in dropped)
        if any(a.get("Active Status") != "Inactive" for a in dropped):
            row["Active Status"] = "Active"      # an item may use one of the active ones
        merges.append(Merge(row["Account"], row.get("Type", ""),
                            usage.get(kept["Account"].lower(), 0),
                            [(a["Account"], a.get("Type", ""), usage.get(a["Account"].lower(), 0))
                             for a in dropped]))

    # Spell every account name in items.csv exactly as in accounts.csv.
    spelling = {a["Account"].lower(): a["Account"] for a in out_accounts if a.get("Account")}
    out_items = []
    for it in items:
        new = dict(it)
        for c in ITEM_ACCOUNT_COLUMNS:
            if new.get(c):
                name = resolve(new[c].strip())
                new[c] = spelling.get(name.lower(), name)
        out_items.append(new)
    merges.sort(key=lambda m: m.kept.lower())
    return out_accounts, out_items, merges


@dataclass
class ExtractResult:
    accounts: int = 0
    merges: list = field(default_factory=list)
    customers: int = 0
    items: int = 0
    invoices: int = 0
    invoice_lines: int = 0
    invoices_without_number: int = 0
    invoices_without_lines: int = 0
    invalid_chars_removed: int = 0
    invoices_missing_customer: int = 0
    invoices_missing_item: int = 0


def _write(path: Path, headers: list[str], rows) -> int:
    tmp = path.with_suffix(".csv.tmp")
    n = 0
    try:
        with tmp.open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow(r)
                n += 1
    except BaseException:
        tmp.unlink(missing_ok=True)   # don't leave a half-written file behind
        raise
    os.replace(tmp, path)
    return n


def _list_records(qb: QuickBooksDesktop, request: str, keep, flt: Filter):
    """Yield list records (customers or items) matching `flt`, filtered on TimeCreated.

    QuickBooks can only filter lists by modified date, so the created-date filter
    is applied here while paging through the list.
    """
    page = min(500, flt.limit) if flt.limit and not (flt.from_date or flt.to_date) else 500
    n = 0
    for el in qb.query(request, "<ActiveStatus>All</ActiveStatus>", page_size=page):
        if not keep(el) or not flt.date_ok(t(el, "TimeCreated")):
            continue
        yield el
        n += 1
        if flt.limit and n >= flt.limit:
            return


def _read_accounts(qb: QuickBooksDesktop, progress) -> list[dict]:
    progress("Reading the chart of accounts...")
    # AccountQuery doesn't support iterators; QuickBooks returns every account at once.
    return [account_row(a) for a in qb.query("AccountQuery", "<ActiveStatus>All</ActiveStatus>",
                                             page_size=None)
            if a.tag == "AccountRet"]


def extract_accounts(qb: QuickBooksDesktop, out_dir: Path, progress=print,
                     merge_duplicates: bool = False) -> ExtractResult:
    """Write the whole chart of accounts (active and inactive) to accounts.csv.

    With `merge_duplicates`, accounts with the same name are merged (see
    merge_duplicate_accounts), counting usage in the items.csv already in `out_dir`,
    and that items.csv is rewritten to use the merged names.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    res = ExtractResult()
    accounts = _read_accounts(qb, progress)
    items_path = out_dir / "items.csv"
    if merge_duplicates:
        items, headers = [], ITEM_HEADERS
        if items_path.is_file():
            with items_path.open(newline="", encoding="utf-8-sig") as fh:
                reader = csv.DictReader(fh)
                headers = list(reader.fieldnames or ITEM_HEADERS)
                items = list(reader)
        else:
            progress(f"note: no {items_path.name} in {out_dir}; duplicates are merged "
                     "without knowing which ones items use")
        accounts, items, res.merges = merge_duplicate_accounts(accounts, items)
        if items and res.merges:
            res.items = _write(items_path, headers, items)
    res.accounts = _write(out_dir / "accounts.csv", ACCOUNT_HEADERS, accounts)
    return res


def extract(qb: QuickBooksDesktop, out_dir: Path, customers: Filter | None = None,
            items: Filter | None = None, invoices: Filter | None = None,
            paid_status: str = "All", progress=print,
            items_overwrite_date: str | None = None,
            merge_duplicates: bool = False) -> ExtractResult:
    """`items_overwrite_date` (YYYY-MM-DD), if given, replaces the Date Created value
    written to items.csv for every item. Item date filters still use each item's
    real QuickBooks Desktop creation date.

    `merge_duplicates` merges accounts with the same name into the one the most
    extracted items use, in both accounts.csv and items.csv."""
    customers, items, invoices = customers or Filter(), items or Filter(), invoices or Filter()
    out_dir.mkdir(parents=True, exist_ok=True)
    res = ExtractResult()
    accounts = _read_accounts(qb, progress)
    if not merge_duplicates:
        res.accounts = _write(out_dir / "accounts.csv", ACCOUNT_HEADERS, accounts)
    customer_names: set[str] = set()
    item_names: set[str] = set()

    progress(f"Reading customers and jobs ({customers.describe('created')})...")

    def customer_rows():
        for c in _list_records(qb, "CustomerQuery", lambda e: e.tag == "CustomerRet", customers):
            row = customer_row(c)
            customer_names.add(row["Customer"])
            yield row
    res.customers = _write(out_dir / "customers.csv", CUSTOMER_HEADERS, customer_rows())

    progress(f"Reading items ({items.describe('created')})...")

    def item_rows():
        for i in _list_records(qb, "ItemQuery",
                               lambda e: e.tag.startswith("Item") and e.tag.endswith("Ret"), items):
            row = item_row(i)
            if items_overwrite_date:
                row["Date Created"] = items_overwrite_date
            item_names.add(row["Item"])
            yield row
    if merge_duplicates:
        # Which duplicate wins depends on the items, so both files are written together.
        accounts, item_list, res.merges = merge_duplicate_accounts(accounts, list(item_rows()))
        res.accounts = _write(out_dir / "accounts.csv", ACCOUNT_HEADERS, accounts)
        res.items = _write(out_dir / "items.csv", ITEM_HEADERS, item_list)
    else:
        res.items = _write(out_dir / "items.csv", ITEM_HEADERS, item_rows())

    progress(f"Reading invoices ({invoices.describe('dated')})...")
    body = ""
    if invoices.from_date or invoices.to_date:
        body += "<TxnDateRangeFilter>"
        body += f"<FromTxnDate>{invoices.from_date}</FromTxnDate>" if invoices.from_date else ""
        body += f"<ToTxnDate>{invoices.to_date}</ToTxnDate>" if invoices.to_date else ""
        body += "</TxnDateRangeFilter>"
    body += f"<PaidStatus>{paid_status}</PaidStatus><IncludeLineItems>true</IncludeLineItems>"
    check_refs = customers.active or items.active

    def invoice_csv_rows():
        page = min(200, invoices.limit) if invoices.limit else 200
        for inv in qb.query("InvoiceQuery", body, page_size=page):
            if inv.tag != "InvoiceRet":
                continue
            res.invoices += 1
            if not t(inv, "RefNumber"):
                res.invoices_without_number += 1
            r = invoice_rows(inv)
            if not r:
                res.invoices_without_lines += 1
            if check_refs:
                if customers.active and ref(inv, "CustomerRef") not in customer_names:
                    res.invoices_missing_customer += 1
                if items.active and any(x["Item"] not in item_names for x in r):
                    res.invoices_missing_item += 1
            res.invoice_lines += len(r)
            yield from r
            if invoices.limit and res.invoices >= invoices.limit:
                return

    _write(out_dir / "invoices.csv", INVOICE_HEADERS, invoice_csv_rows())
    res.invalid_chars_removed = qb.invalid_chars_removed
    return res
