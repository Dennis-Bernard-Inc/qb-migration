"""Pull Customers, Items and Invoices out of QuickBooks Desktop into CSV files.

The CSV headers match the QuickBooks Desktop export headers that
`qbmigrate.sources` already understands, so the files feed straight into
`validate`, `customers`, `items` and `invoices`.
"""
from __future__ import annotations

import csv
import os
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from .qbsdk import QuickBooksDesktop

EXTRACT_FOLDER = "Quickbooks-Extract"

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
    """The user's Documents\\Quickbooks-Extract folder.

    On Windows this asks the shell for the real Documents location, which
    differs from ~/Documents when Documents is redirected to OneDrive.
    """
    docs = None
    if sys.platform == "win32":
        try:
            from win32com.shell import shell, shellcon  # type: ignore
            docs = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PERSONAL, None, 0))
        except Exception:
            docs = None
    if docs is None:
        docs = Path(os.environ.get("USERPROFILE") or Path.home()) / "Documents"
    return docs / EXTRACT_FOLDER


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
class ExtractResult:
    customers: int = 0
    items: int = 0
    invoices: int = 0
    invoice_lines: int = 0
    invoices_without_number: int = 0
    invoices_without_lines: int = 0
    invalid_chars_removed: int = 0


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


def extract(qb: QuickBooksDesktop, out_dir: Path, from_date: str | None = None,
            to_date: str | None = None, paid_status: str = "All",
            progress=print) -> ExtractResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    res = ExtractResult()

    progress("Reading customers and jobs...")
    res.customers = _write(out_dir / "customers.csv", CUSTOMER_HEADERS,
                           (customer_row(c) for c in
                            qb.query("CustomerQuery", "<ActiveStatus>All</ActiveStatus>")
                            if c.tag == "CustomerRet"))

    progress("Reading items...")
    res.items = _write(out_dir / "items.csv", ITEM_HEADERS,
                       (item_row(i) for i in
                        qb.query("ItemQuery", "<ActiveStatus>All</ActiveStatus>")
                        if i.tag.startswith("Item") and i.tag.endswith("Ret")))

    progress("Reading invoices...")
    body = ""
    if from_date or to_date:
        body += "<TxnDateRangeFilter>"
        body += f"<FromTxnDate>{from_date}</FromTxnDate>" if from_date else ""
        body += f"<ToTxnDate>{to_date}</ToTxnDate>" if to_date else ""
        body += "</TxnDateRangeFilter>"
    body += f"<PaidStatus>{paid_status}</PaidStatus><IncludeLineItems>true</IncludeLineItems>"

    def rows():
        for inv in qb.query("InvoiceQuery", body, page_size=200):
            if inv.tag != "InvoiceRet":
                continue
            res.invoices += 1
            if not t(inv, "RefNumber"):
                res.invoices_without_number += 1
            r = invoice_rows(inv)
            if not r:
                res.invoices_without_lines += 1
            res.invoice_lines += len(r)
            yield from r

    _write(out_dir / "invoices.csv", INVOICE_HEADERS, rows())
    res.invalid_chars_removed = qb.invalid_chars_removed
    return res
