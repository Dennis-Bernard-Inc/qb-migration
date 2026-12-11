"""Readers for CSV files exported from QuickBooks Desktop Enterprise.

Column headers are matched case/punctuation-insensitively against the aliases
below, so the stock QBD exports (Customer Center > Excel > Export Customer List,
Item List > Excel > Export, Reports > List > Account Listing exported to CSV, and a
Transaction Detail report filtered to invoices)
work without editing. Add aliases here if your exports use other headers.
"""
from __future__ import annotations

import csv
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path


def _norm(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").lower())


CUSTOMER_COLUMNS = {
    "name": ["customer", "customerjob", "name", "customername", "fullname", "displayname"],
    "company": ["company", "companyname"],
    "title": ["mrms", "mrmsetc", "salutation"],
    "first": ["firstname", "first"],
    "middle": ["mi", "middlename", "middleinitial"],
    "last": ["lastname", "last"],
    "phone": ["mainphone", "phone"],
    "alt_phone": ["altphone", "alternatephone", "workphone"],
    "mobile": ["mobile", "mobilephone", "cell"],
    "fax": ["fax"],
    "email": ["mainemail", "email", "emailaddress"],
    "website": ["website", "webaddress"],
    "notes": ["note", "notes"],
    "active": ["activestatus", "active"],
    "resale": ["resalenum", "resalenumber"],
    "terms": ["terms"],
    "account_no": ["accountno", "accountnumber"],
    **{f"bill{i}": [f"billto{i}", f"billingaddress{i}", f"billaddress{i}"] for i in range(1, 6)},
    "bill_city": ["billtocity", "billingcity"],
    "bill_state": ["billtostate", "billingstate"],
    "bill_zip": ["billtozip", "billtopostalcode", "billingzip"],
    "bill_country": ["billtocountry", "billingcountry"],
    **{f"ship{i}": [f"shipto{i}", f"shippingaddress{i}", f"shipaddress{i}"] for i in range(1, 6)},
    "ship_city": ["shiptocity", "shippingcity"],
    "ship_state": ["shiptostate", "shippingstate"],
    "ship_zip": ["shiptozip", "shiptopostalcode", "shippingzip"],
    "ship_country": ["shiptocountry", "shippingcountry"],
}

ITEM_COLUMNS = {
    "type": ["type", "itemtype"],
    "name": ["item", "name", "itemname", "fullname"],
    "description": ["description", "salesdescription"],
    "purchase_description": ["purchasedescription"],
    "account": ["account", "incomeaccount"],
    "cogs_account": ["cogsaccount", "expenseaccount"],
    "asset_account": ["assetaccount"],
    "price": ["price", "salesprice", "rate"],
    "cost": ["cost", "purchasecost"],
    "qty": ["quantityonhand", "qtyonhand", "onhand"],
    "sku": ["sku", "mpn", "manufacturerspartnumber"],
    "tax_code": ["salestaxcode", "taxcode"],
    "active": ["activestatus", "active"],
}

ACCOUNT_COLUMNS = {
    "name": ["account", "name", "fullname", "accountname"],
    "type": ["type", "accounttype"],
    "number": ["accnt", "accntno", "accountnumber", "acctnum", "number"],
    "description": ["description", "desc"],
    "active": ["activestatus", "active"],
    "special": ["specialaccounttype"],
}

INVOICE_COLUMNS = {
    "type": ["type", "transactiontype"],
    "num": ["num", "invoicenumber", "invoiceno", "number", "refno"],
    "date": ["date", "invoicedate", "txndate"],
    "customer": ["name", "customer", "customerjob", "sourcename"],
    "item": ["item", "itemname", "product", "productservice"],
    "description": ["itemdescription", "description", "linedescription"],
    "qty": ["qty", "quantity"],
    "rate": ["salesprice", "rate", "unitprice", "price"],
    "amount": ["amount", "lineamount"],
    "due_date": ["duedate"],
    "terms": ["terms"],
    "memo": ["memo", "invoicememo"],
    "po": ["po", "ponumber", "pono"],
    "tax_code": ["salestaxcode", "taxcode", "tax"],
    "ship_date": ["shipdate"],
    "txn_id": ["qbdtxnid", "txnid"],
    "sales_tax": ["invoicesalestax", "salestaxtotal"],
    "paid": ["paid", "ispaid"],
    "sku": ["sku", "mpn", "manufacturerspartnumber"],
    "open_balance": ["openbalance", "balanceremaining", "balancedue"],
}

# QBD item type -> QBO item type. None means "not migrated as an item".
ITEM_TYPE_MAP = {
    "service": "Service",
    "inventorypart": "Inventory",
    "inventoryassembly": "Inventory",
    "noninventorypart": "NonInventory",
    "othercharge": "Service",
    "discount": "Service",
    "group": None,
    "subtotal": None,
    "payment": None,
    "salestaxitem": None,
    "salestaxgroup": None,
    "fixedasset": None,
}


# QBD account type -> (QBO AccountType, default AccountSubType). None: not created in QBO
# (QBO keeps its own A/R and A/P accounts, and non-posting accounts are internal).
ACCOUNT_TYPE_MAP = {
    "bank": ("Bank", "Checking"),
    "accountsreceivable": None,
    "othercurrentasset": ("Other Current Asset", "OtherCurrentAssets"),
    "fixedasset": ("Fixed Asset", "OtherFixedAssets"),
    "otherasset": ("Other Asset", "OtherLongTermAssets"),
    "accountspayable": None,
    "creditcard": ("Credit Card", "CreditCard"),
    "othercurrentliability": ("Other Current Liability", "OtherCurrentLiabilities"),
    "longtermliability": ("Long Term Liability", "OtherLongTermLiabilities"),
    "equity": ("Equity", "OwnersEquity"),
    "income": ("Income", "SalesOfProductIncome"),
    "costofgoodssold": ("Cost of Goods Sold", "SuppliesMaterialsCogs"),
    "expense": ("Expense", "OtherMiscellaneousServiceCost"),
    "otherincome": ("Other Income", "OtherMiscellaneousIncome"),
    "otherexpense": ("Other Expense", "OtherMiscellaneousExpense"),
    "nonposting": None,
}


class SourceError(Exception):
    pass


def _read_rows(path: Path, columns: dict[str, list[str]]) -> list[dict]:
    """Read a CSV and remap its headers to canonical field names.

    Skips leading junk rows (QBD reports sometimes add a title block) by finding
    the first row that matches at least two known headers.
    """
    with path.open(newline="", encoding="utf-8-sig", errors="replace") as fh:
        rows = list(csv.reader(fh))
    alias = {a: canon for canon, names in columns.items() for a in names}
    header_idx = None
    for i, row in enumerate(rows[:25]):
        if sum(1 for c in row if _norm(c) in alias) >= 2:
            header_idx = i
            break
    if header_idx is None:
        raise SourceError(f"{path}: could not find a header row with recognised column names")
    mapping: dict[int, str] = {}
    for col, h in enumerate(rows[header_idx]):
        canon = alias.get(_norm(h))
        if canon and canon not in mapping.values():
            mapping[col] = canon
    out = []
    for lineno, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        if not any(c.strip() for c in row):
            continue
        rec = {canon: (row[col].strip() if col < len(row) else "") for col, canon in mapping.items()}
        rec["_line"] = lineno
        out.append(rec)
    return out


def money(value: str) -> Decimal | None:
    v = (value or "").strip().replace("$", "").replace(",", "")
    if not v:
        return None
    neg = v.startswith("(") and v.endswith(")")
    v = v.strip("()")
    try:
        d = Decimal(v)
    except InvalidOperation:
        raise SourceError(f"not a number: {value!r}")
    return -d if neg else d


def date(value: str) -> str | None:
    v = (value or "").strip()
    if not v:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%d-%b-%y", "%b %d, %Y"):
        try:
            return datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise SourceError(f"unrecognised date: {value!r}")


def is_active(value: str) -> bool:
    return _norm(value) not in ("inactive", "no", "false", "0", "n")


# --- Customers ---------------------------------------------------------------
@dataclass
class CustomerRec:
    full_name: str          # QBD "Customer:Job:Sub-job"
    fields: dict
    line: int

    @property
    def parts(self) -> list[str]:
        return [p.strip() for p in self.full_name.split(":")]

    @property
    def parent_full_name(self) -> str | None:
        return ":".join(self.parts[:-1]) or None


def read_customers(path: Path) -> list[CustomerRec]:
    recs = []
    for r in _read_rows(path, CUSTOMER_COLUMNS):
        name = r.get("name", "")
        if not name:
            continue
        recs.append(CustomerRec(full_name=name, fields=r, line=r["_line"]))
    # Parents must be created before their jobs.
    recs.sort(key=lambda c: len(c.parts))
    return recs


# --- Items -------------------------------------------------------------------
@dataclass
class ItemRec:
    full_name: str
    qbd_type: str
    qbo_type: str | None
    fields: dict
    line: int


def read_items(path: Path) -> list[ItemRec]:
    recs = []
    for r in _read_rows(path, ITEM_COLUMNS):
        name = r.get("name", "")
        if not name:
            continue
        t = r.get("type", "")
        recs.append(ItemRec(full_name=name, qbd_type=t,
                            qbo_type=ITEM_TYPE_MAP.get(_norm(t), "Service" if not t else None),
                            fields=r, line=r["_line"]))
    return recs


# --- Accounts ----------------------------------------------------------------
@dataclass
class AccountRec:
    full_name: str          # QBD "Parent:Sub-account"
    qbd_type: str
    fields: dict
    line: int

    @property
    def parts(self) -> list[str]:
        return [p.strip() for p in self.full_name.split(":")]

    @property
    def parent_full_name(self) -> str | None:
        return ":".join(self.parts[:-1]) or None

    @property
    def qbo_type(self) -> tuple[str, str] | None:
        return ACCOUNT_TYPE_MAP.get(_norm(self.qbd_type))


def read_accounts(path: Path) -> list[AccountRec]:
    recs = []
    for r in _read_rows(path, ACCOUNT_COLUMNS):
        name = r.get("name", "")
        if not name:
            continue
        recs.append(AccountRec(full_name=name, qbd_type=r.get("type", ""), fields=r,
                               line=r["_line"]))
    # Parents must be created before their sub-accounts.
    recs.sort(key=lambda a: len(a.parts))
    return recs


# --- Invoices ----------------------------------------------------------------
@dataclass
class InvoiceLine:
    item: str
    description: str
    qty: Decimal | None
    rate: Decimal | None
    amount: Decimal
    tax_code: str
    line: int
    rate_text: str = ""       # the rate as written in the file, e.g. "12.50" or "10%"
    sku: str = ""             # the item's SKU (QBD Manufacturer's Part Number), if any


@dataclass
class InvoiceRec:
    num: str
    customer: str
    date: str | None
    due_date: str | None
    terms: str
    memo: str
    po: str
    ship_date: str | None
    lines: list[InvoiceLine] = field(default_factory=list)
    first_line: int = 0
    txn_id: str = ""
    sales_tax: Decimal = Decimal("0")   # QBD's sales tax total for the invoice
    paid: bool = False                  # QBD marks the invoice paid
    open_balance: Decimal | None = None  # what is still owed in QBD (None: not in the file)

    @property
    def key(self) -> str:
        # SDK extracts carry QuickBooks' own transaction ID, which is unique even
        # when an invoice number is blank or reused.
        return self.txn_id or f"{self.num}|{self.customer}"

    @property
    def total(self) -> Decimal:
        return sum((l.amount for l in self.lines), Decimal("0"))


def read_invoices(path: Path, negate_amounts: bool = False) -> tuple[list[InvoiceRec], list[str]]:
    """Group line-per-row exports into invoices. Returns (invoices, warnings)."""
    invoices: "OrderedDict[str, InvoiceRec]" = OrderedDict()
    warnings: list[str] = []
    sign = Decimal(-1) if negate_amounts else Decimal(1)
    for r in _read_rows(path, INVOICE_COLUMNS):
        ln = r["_line"]
        if r.get("type") and _norm(r["type"]) != "invoice":
            continue
        num, cust, txn = r.get("num", ""), r.get("customer", ""), r.get("txn_id", "")
        if not cust or not (num or txn):
            if r.get("item") or r.get("amount"):
                warnings.append(f"line {ln}: skipped, missing invoice number or customer")
            continue
        key = txn or f"{num}|{cust}"
        inv = invoices.get(key)
        if inv is None:
            inv = invoices[key] = InvoiceRec(
                num=num, customer=cust, date=date(r.get("date", "")),
                due_date=date(r.get("due_date", "")), terms=r.get("terms", ""),
                memo=r.get("memo", ""), po=r.get("po", ""),
                ship_date=date(r.get("ship_date", "")), first_line=ln, txn_id=txn,
                sales_tax=(money(r.get("sales_tax", "")) or Decimal("0")) * sign,
                paid=_norm(r.get("paid", "")) in ("yes", "true", "y", "1", "paid"),
                open_balance=money(r.get("open_balance", "")))
        item = r.get("item", "")
        if not item:
            # Header / A/R posting rows in a Transaction Detail report have no item.
            continue
        amount = money(r.get("amount", ""))
        rate_raw = r.get("rate", "")
        qty = money(r.get("qty", ""))
        rate = None if rate_raw.strip().endswith("%") else money(rate_raw)
        if amount is None:
            if qty is not None and rate is not None:
                amount = (qty * rate).quantize(Decimal("0.01"))
            else:
                warnings.append(f"line {ln}: skipped line for {item!r}, no amount")
                continue
        inv.lines.append(InvoiceLine(
            item=item, description=r.get("description", ""),
            qty=None if qty is None else abs(qty), rate=rate, amount=amount * sign,
            tax_code=r.get("tax_code", ""), line=ln, rate_text=rate_raw.strip(),
            sku=r.get("sku", "").strip()))
    result = []
    for inv in invoices.values():
        if not inv.lines:
            warnings.append(f"invoice {inv.num} ({inv.customer}): no item lines, skipped")
        else:
            result.append(inv)
    return result, warnings
