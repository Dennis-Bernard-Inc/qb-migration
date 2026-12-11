"""Account, Customer, Item (product/service) and Invoice migration into QuickBooks Online.

Every run is idempotent: records already in the state file, or already present
in QBO under the same name / invoice number, are not created again.
"""
from __future__ import annotations

import re
from datetime import date as _date
from decimal import Decimal

from .client import QBOClient, QBOError, q
from .config import Config
from .sources import (ACCOUNT_TYPE_MAP, AccountRec, CustomerRec, InvoiceRec, ItemRec, _norm,
                      money)
from .state import State

DUPLICATE_NAME = "6240"

# What QBO requires of the accounts on an inventory item: (AccountType, AccountSubType).
INVENTORY_ACCOUNTS = {
    "account": ("Income", "SalesOfProductIncome"),
    "asset_account": ("Other Current Asset", "Inventory"),
    "cogs_account": ("Cost of Goods Sold", "SuppliesMaterialsCogs"),
}
SUBTYPE_LABELS = {"SalesOfProductIncome": "Sales of Product Income", "Inventory": "Inventory",
                  "SuppliesMaterialsCogs": "Supplies & Materials - COGS"}

_EMAIL_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    rf"@(?:{_EMAIL_LABEL}\.)+[A-Za-z]{{2,63}}$"
)


def pick_email(raw: str) -> tuple[str | None, str]:
    """Return (first valid address, note). QBD fields may hold several addresses
    separated by ';' or ','. The note is empty when nothing was removed."""
    raw = (raw or "").strip()
    if not raw:
        return None, ""
    candidates = [c.strip().strip("<>") for c in re.split(r"[;,\s]+", raw) if c.strip()]
    for c in candidates:
        if len(c) <= 100 and EMAIL_RE.match(c):
            dropped = [x for x in candidates if x != c]
            return c, (f"other email(s) not used as primary, saved to Notes: {', '.join(dropped)}" if dropped else "")
    return None, f"invalid email removed and saved to Notes: {raw!r}"


def _is_email_error(e: QBOError) -> bool:
    return any("email" in f"{x.get('Message', '')} {x.get('Detail', '')} {x.get('element', '')}".lower()
               for x in e.errors)


def _notes_with(notes: str, lines: list[str], limit: int = 2000) -> str:
    """Append lines to customer notes, trimming the original text (not the
    appended lines) if the result would exceed QBO's 2000-character limit."""
    notes = (notes or "").strip()
    if not lines:
        return notes[:limit]
    tail = "\n".join(lines)[:limit]
    room = limit - len(tail) - 1
    head = notes[:room].rstrip() if room > 0 else ""
    return f"{head}\n{tail}" if head else tail


def _trim(value: str, n: int) -> str:
    return (value or "").strip()[:n]


def _phone(v: str) -> dict | None:
    return {"FreeFormNumber": _trim(v, 30)} if v else None


def _addr(f: dict, prefix: str) -> dict | None:
    a = {f"Line{i}": _trim(f.get(f"{prefix}{i}", ""), 500) for i in range(1, 6)}
    a.update({
        "City": _trim(f.get(f"{prefix}_city", ""), 255),
        "CountrySubDivisionCode": _trim(f.get(f"{prefix}_state", ""), 255),
        "PostalCode": _trim(f.get(f"{prefix}_zip", ""), 30),
        "Country": _trim(f.get(f"{prefix}_country", ""), 255),
    })
    a = {k: v for k, v in a.items() if v}
    return a or None


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", {})}


class Migrator:
    def __init__(self, client: QBOClient, cfg: Config, state: State):
        self.c = client
        self.cfg = cfg
        self.s = state
        self._terms: dict[str, str] | None = None
        self._accounts: dict[str, dict] | None = None
        self.ref_notes: list[str] = []     # account substitutions made for the current item
        self.counts: dict[str, int] = {}

    def _count(self, result: str) -> None:
        self.counts[result] = self.counts.get(result, 0) + 1

    def _record(self, entity: str, src: str, result: str, qbo_id: str = "", msg: str = "") -> None:
        self._count(result)
        self.s.log(entity, src, result, qbo_id, msg)
        if result == "failed":
            print(f"  FAILED {entity} {src!r}: {msg}")

    # --- lookups ------------------------------------------------------------
    def term_id(self, name: str) -> str | None:
        if not name:
            return None
        if self._terms is None:
            self._terms = {t["Name"].lower(): t["Id"] for t in self.c.query("SELECT * FROM Term")}
        return self._terms.get(name.lower())

    def accounts(self) -> dict[str, dict]:
        """QBO accounts by lower-case full name ("Parent:Sub-account").

        Only full names are used, never the short name alone: accounts with the same
        name can exist under different parents, often with different types, and a
        short-name match could pick the wrong one.
        """
        if self._accounts is None:
            self._accounts = {}
            for a in self.c.query("SELECT * FROM Account WHERE Active IN (true, false)"):
                self._accounts.setdefault(a.get("FullyQualifiedName", a["Name"]).lower(), a)
        return self._accounts

    def account_ref(self, preferred: str, fallback: str, label: str,
                    required: tuple[str, str] | None = None) -> dict:
        """`required`: the (AccountType, AccountSubType) QBO insists on for this use."""
        acct = self.accounts().get((preferred or "").lower()) or self.accounts().get(fallback.lower())
        if acct and required and acct.get("AccountType") != required[0]:
            # QBD lets an inventory item use any account (often Cost of Goods Sold as the
            # income account of a component); QBO doesn't, so use the QBO_* default.
            default = self.accounts().get(fallback.lower())
            if default and (default.get("AccountType"), default.get("AccountSubType")) == required:
                self.ref_notes.append(
                    f"{label} account {acct.get('FullyQualifiedName', acct['Name'])!r} "
                    f"({acct.get('AccountType')}) can't be used by an inventory item in QBO; "
                    f"used {default.get('FullyQualifiedName', default['Name'])!r}")
                acct = default
        if acct and required and (acct.get("AccountType"), acct.get("AccountSubType")) != required:
            raise QBOError(400, f"{label} account {acct.get('FullyQualifiedName', acct['Name'])!r} "
                                f"is {acct.get('AccountType')} / {acct.get('AccountSubType')} in "
                                f"QBO; an inventory item needs {required[0]} / "
                                f"{SUBTYPE_LABELS[required[1]]}. " + (
                                    "Run `python -m qbmigrate accounts` to fix it, or change the "
                                    "account's detail type in QBO's chart of accounts."
                                    if acct.get("AccountType") == required[0] else
                                    f"The default {fallback!r} can't stand in for it (it's missing "
                                    "or isn't that type either): run `python -m qbmigrate "
                                    "accounts` to create or fix it, set the matching "
                                    "QBO_*_ACCOUNT in .env to an account of that type, or "
                                    "point the item at another account in items.csv."))
        if not acct:
            raise QBOError(400, f"No {label} account named {preferred or fallback!r} in QBO; "
                                f"run `python -m qbmigrate accounts` to create the accounts "
                                f"from accounts.csv, create it yourself, or set the matching "
                                f"QBO_*_ACCOUNT variable.")
        return {"value": acct["Id"]}

    # --- accounts -------------------------------------------------------------
    def migrate_accounts(self, recs: list[AccountRec], items: list[ItemRec] | None = None,
                         everything: bool = False) -> None:
        """Create QBD accounts that QBO doesn't have yet.

        By default only the accounts that the items in `items` use (and their parent
        accounts) are created. With `everything`, the whole chart of accounts is.
        Accounts already in QBO with the same full name are matched, not duplicated.
        """
        done = self.s["accounts"]
        used: dict[str, str] = {}          # lower-case full name -> name as in items.csv
        inventory_use: dict[str, set[tuple[str, str]]] = {}   # lower name -> required types
        for it in items or []:
            if it.qbo_type is None:        # skipped item types never reach QBO
                continue
            for col in ("account", "cogs_account", "asset_account"):
                name = (it.fields.get(col) or "").strip()
                if name:
                    used.setdefault(name.lower(), name)
            if it.qbo_type == "Inventory":
                defaults = {"account": self.cfg.income_account,
                            "cogs_account": self.cfg.expense_account,
                            "asset_account": self.cfg.asset_account}
                for col, required in INVENTORY_ACCOUNTS.items():
                    # A blank cell (or no such column) means items uses the QBO_* default.
                    name = (it.fields.get(col) or "").strip() or defaults[col]
                    if name:
                        inventory_use.setdefault(name.lower(), set()).add(required)

        in_file = {r.full_name.lower() for r in recs}
        if not everything:
            needed = set()
            for name in used:
                parts = name.split(":")
                needed.update(":".join(parts[:n]).strip() for n in range(1, len(parts) + 1))
            recs = [r for r in recs if r.full_name.lower() in needed]
            for name in sorted(set(used) - in_file):
                if name not in self.accounts() and used[name] not in done:
                    self._record("Account", used[name], "failed",
                                 msg="used by items.csv but not in accounts.csv")

        by_id = {a["Id"]: a for a in self.accounts().values()}
        for rec in recs:
            key = rec.full_name
            if key in done:
                acct = by_id.get(done[key])
                expected = _trim(rec.parts[-1].replace('"', "'"), 100)
                full = (acct or {}).get("FullyQualifiedName", (acct or {}).get("Name", ""))
                if acct and (full.lower() == key.lower() or (
                        expected != rec.parts[-1] and acct["Name"].lower() == expected.lower())):
                    self._count("already migrated")
                    continue
                # The QBO account this was matched to was renamed or deleted since (e.g. to
                # make room for the QBD account), or an earlier version matched it on its
                # short name to an account under another parent: match or create it again.
                del done[key]
                self._count("matched again")
            kind = _norm(rec.qbd_type)
            mapped = ACCOUNT_TYPE_MAP.get(kind)
            existing = self.accounts().get(key.lower())
            if existing:
                done[key] = existing["Id"]
                notes = []
                if not existing.get("Active", True):
                    notes.append("inactive in QBO")
                if mapped and existing.get("AccountType") != mapped[0]:
                    notes.append(f"QBO type is {existing.get('AccountType')!r}, "
                                 f"QBD type is {rec.qbd_type!r}")
                self._record("Account", key, "matched existing", done[key], "; ".join(notes))
                self.s.save()
                continue
            if kind not in ACCOUNT_TYPE_MAP:
                self._record("Account", key, "failed",
                             msg=f"unknown account type {rec.qbd_type!r}")
                continue
            if mapped is None:
                self._record("Account", key, "skipped",
                             msg=f"QBD type {rec.qbd_type!r} is not created; QBO has its own")
                continue
            acct_type, sub_type = mapped
            notes = []
            # Inventory items need a particular detail type. If the QBD type differs
            # altogether, the account is created as it was and items use the QBO_* default.
            fitting = [r for r in inventory_use.get(key.lower(), ()) if r[0] == acct_type]
            if fitting:
                sub_type = fitting[0][1]
            elif _norm(rec.fields.get("special", "")) == "inventoryassets" \
                    and acct_type == "Other Current Asset":
                sub_type = "Inventory"
            parent_id = None
            if rec.parent_full_name:
                parent = self.accounts().get(rec.parent_full_name.lower())
                parent_id = done.get(rec.parent_full_name) or (parent or {}).get("Id")
                if not parent_id:
                    self._record("Account", key, "failed",
                                 msg=f"parent account {rec.parent_full_name!r} was not migrated")
                    continue
            f = rec.fields
            name = _trim(rec.parts[-1].replace('"', "'"), 100)
            payload = _clean({
                "Name": name,
                "AccountType": acct_type,
                "AccountSubType": sub_type,
                "Description": _trim(f.get("description", ""), 100),
                "AcctNum": _trim(f.get("number", ""), 20),
            })
            if parent_id:
                payload.update({"SubAccount": True, "ParentRef": {"value": parent_id}})
            if name != rec.parts[-1]:
                notes.append(f"name set to {name!r}")
            try:
                try:
                    created = self.c.create("Account", payload)
                except QBOError as e:
                    if "AcctNum" not in payload:
                        raise
                    # Account numbers can be off in QBO, or the number already used.
                    num = payload.pop("AcctNum")
                    created = self.c.create("Account", payload)
                    notes.append(f"account number {num!r} not set ({e.summary()})")
            except QBOError as e:
                self._record("Account", key, "failed", msg=e.summary())
                continue
            done[key] = created["Id"]
            self.accounts()[key.lower()] = created     # the QBD name, even if QBO changed it
            self.accounts().setdefault((created.get("FullyQualifiedName") or key).lower(), created)
            if everything and not _is_active(f) and key.lower() not in used:
                self.s["deactivate"][f"Account:{created['Id']}"] = key
            self._record("Account", key, "created", created["Id"], "; ".join(notes))
            self.s.save()

        # Inventory items fall back to the QBO_* default accounts (for a blank cell, or an
        # account of a type QBO won't accept), so make sure those exist.
        if any(it.qbo_type == "Inventory" for it in items or []):
            for name, required in ((self.cfg.income_account, INVENTORY_ACCOUNTS["account"]),
                                   (self.cfg.expense_account, INVENTORY_ACCOUNTS["cogs_account"]),
                                   (self.cfg.asset_account, INVENTORY_ACCOUNTS["asset_account"])):
                self._ensure_default_account(name, required)
                inventory_use.setdefault(name.lower(), set()).add(required)

        # Accounts that inventory items use must have the type QBO requires, whether
        # this run created them, an earlier run matched them, or they were already in QBO.
        for name, needs in sorted(inventory_use.items()):
            acct = self.accounts().get(name)
            for required in sorted(needs):
                # Another type altogether: items use the QBO_* default account instead.
                if acct and acct.get("AccountType") == required[0]:
                    self._fix_inventory_account(acct, required)

    def _ensure_default_account(self, name: str, required: tuple[str, str]) -> None:
        name = (name or "").strip()
        if not name or self.accounts().get(name.lower()):
            return
        if ":" in name or '"' in name:
            self._record("Account", name, "failed",
                         msg="QBO_* default account is missing in QBO; create it yourself "
                             "(a sub-account or a name with quotes isn't created automatically)")
            return
        try:
            created = self.c.create("Account", {"Name": name[:100], "AccountType": required[0],
                                                "AccountSubType": required[1]})
        except QBOError as e:
            self._record("Account", name, "failed", msg=f"creating QBO_* default: {e.summary()}")
            return
        self.accounts()[name.lower()] = created
        self._record("Account", name, "created", created["Id"],
                     f"QBO_* default for inventory items, as {required[0]} / "
                     f"{SUBTYPE_LABELS[required[1]]}")
        self.s.save()

    def _fix_inventory_account(self, acct: dict, required: tuple[str, str]) -> None:
        full = acct.get("FullyQualifiedName", acct["Name"])
        have = (acct.get("AccountType"), acct.get("AccountSubType"))
        if have == required:
            return
        want = f"{required[0]} / {SUBTYPE_LABELS[required[1]]}"
        try:
            obj = self.c.read("Account", acct["Id"])
            updated = self.c.sparse_update("Account", {
                "Id": acct["Id"], "SyncToken": obj["SyncToken"], "Name": obj["Name"],
                "AccountSubType": required[1]})
        except QBOError as e:
            self._record("Account", full, "failed", acct["Id"],
                         f"could not change the detail type to {want}: {e.summary()}")
            return
        acct.update(updated)
        self._record("Account", full, "detail type changed", acct["Id"],
                     f"from {have[1]} to {SUBTYPE_LABELS[required[1]]}, "
                     "because inventory items use it")
        self.s.save()

    # --- customers ------------------------------------------------------------
    def migrate_customers(self, recs: list[CustomerRec]) -> None:
        done = self.s["customers"]
        existing = {}
        for cust in self.c.query("SELECT * FROM Customer WHERE Active IN (true, false)"):
            existing[cust.get("FullyQualifiedName", cust["DisplayName"]).lower()] = cust["Id"]
        for rec in recs:
            key = rec.full_name
            if key in done:
                self._count("already migrated")
                continue
            if key.lower() in existing:
                done[key] = existing[key.lower()]
                self._record("Customer", key, "matched existing", done[key])
                self.s.save()
                continue
            parent_id = None
            if rec.parent_full_name:
                parent_id = done.get(rec.parent_full_name)
                if not parent_id:
                    self._record("Customer", key, "failed",
                                 msg=f"parent {rec.parent_full_name!r} was not migrated")
                    continue
            payload, notes = self._customer_payload(rec, parent_id)
            created, error = None, None
            for _ in range(3):
                try:
                    created = self.c.create("Customer", payload)
                    break
                except QBOError as e:
                    error = e
                    if DUPLICATE_NAME in e.codes and payload["DisplayName"] == rec.parts[-1]:
                        # DisplayName must be unique across customers, vendors and employees.
                        alt = " - ".join(rec.parts) if parent_id else f"{rec.parts[-1]} (Customer)"
                        payload["DisplayName"] = _trim(alt, 500)
                        notes.append(f"DisplayName set to {payload['DisplayName']!r}")
                    elif _is_email_error(e) and "PrimaryEmailAddr" in payload:
                        bad = payload.pop("PrimaryEmailAddr")["Address"]
                        payload["Notes"] = _notes_with(payload.get("Notes", ""),
                                                       [f"Email rejected by QuickBooks Online: {bad}"])
                        notes.append(f"email rejected by QBO, removed and saved to Notes: {bad!r}")
                    else:
                        break
            if created is None:
                self._record("Customer", key, "failed", msg=error.summary() if error else "unknown")
                continue
            done[key] = created["Id"]
            if not _is_active(rec.fields):
                self.s["deactivate"][f"Customer:{created['Id']}"] = key
            self._record("Customer", key, "created", created["Id"], "; ".join(notes))
            self.s.save()

    def _customer_payload(self, rec: CustomerRec, parent_id: str | None) -> tuple[dict, list[str]]:
        f = rec.fields
        notes = f.get("notes", "")
        if f.get("account_no"):
            notes = (notes + f"\nQBD Account No.: {f['account_no']}").strip()
        email, email_note = pick_email(f.get("email", ""))
        report_notes = [email_note] if email_note else []
        raw_email = (f.get("email", "") or "").strip()
        parts = [c.strip("<>") for c in re.split(r"[;,\s]+", raw_email) if c.strip("<>")]
        extra = [c for c in parts if c != email and EMAIL_RE.match(c)]
        email_lines = []
        if extra:
            email_lines.append("Other emails: " + ", ".join(extra))
        if raw_email and (email is None or any(not EMAIL_RE.match(c) for c in parts)):
            # Keep the original field verbatim so nothing is lost.
            email_lines.append(f"Invalid email from QuickBooks Desktop: {raw_email}")
        notes = _notes_with(notes, email_lines)
        payload = _clean({
            "DisplayName": _trim(rec.parts[-1], 500),
            "CompanyName": _trim(f.get("company", ""), 100),
            "Title": _trim(f.get("title", ""), 16),
            "GivenName": _trim(f.get("first", ""), 100),
            "MiddleName": _trim(f.get("middle", ""), 100),
            "FamilyName": _trim(f.get("last", ""), 100),
            "PrimaryPhone": _phone(f.get("phone", "")),
            "AlternatePhone": _phone(f.get("alt_phone", "")),
            "Mobile": _phone(f.get("mobile", "")),
            "Fax": _phone(f.get("fax", "")),
            "PrimaryEmailAddr": {"Address": email} if email else None,
            "WebAddr": {"URI": f["website"]} if f.get("website") else None,
            "BillAddr": _addr(f, "bill"),
            "ShipAddr": _addr(f, "ship"),
            "Notes": notes,
            "ResaleNum": _trim(f.get("resale", ""), 16),
        })
        term = self.term_id(f.get("terms", ""))
        if term:
            payload["SalesTermRef"] = {"value": term}
        if parent_id:
            payload["Job"] = True
            payload["ParentRef"] = {"value": parent_id}
        return payload, report_notes

    # --- items ----------------------------------------------------------------
    def qbo_item_name(self, full_name: str) -> str:
        name = self.cfg.item_name_separator.join(p.strip() for p in full_name.split(":"))
        return re.sub(r"[\t\r\n:]", " ", name)[:100]

    def migrate_items(self, recs: list[ItemRec], inventory_start: str | None = None) -> None:
        done, skipped = self.s["items"], self.s["items_skipped"]
        existing = {i["Name"].lower(): i["Id"]
                    for i in self.c.query("SELECT * FROM Item WHERE Active IN (true, false)")}
        start = inventory_start or _date.today().isoformat()
        for rec in recs:
            key = rec.full_name
            if key in done or key in skipped:
                self._count("already migrated" if key in done else "skipped")
                continue
            if rec.qbo_type is None:
                skipped[key] = rec.qbd_type
                self._record("Item", key, "skipped", msg=f"QBD type {rec.qbd_type!r} is not migrated")
                continue
            name = self.qbo_item_name(key)
            if name.lower() in existing:
                done[key] = existing[name.lower()]
                self._record("Item", key, "matched existing", done[key])
                self.s.save()
                continue
            payload = None
            self.ref_notes = []
            try:
                payload = self._item_payload(rec, name, start)
                created = self.c.create("Item", payload)
            except QBOError as e:
                msg = e.summary()
                if payload and "6430" in e.codes:
                    msg += " | accounts sent: " + self._describe_accounts(payload)
                self._record("Item", key, "failed", msg=msg)
                continue
            done[key] = created["Id"]
            if not _is_active(rec.fields):
                self.s["deactivate"][f"Item:{created['Id']}"] = key
            notes = ([] if name == key else [f"name set to {name!r}"]) + self.ref_notes
            self._record("Item", key, "created", created["Id"], "; ".join(notes))
            self.s.save()

    def _describe_accounts(self, payload: dict) -> str:
        """Which accounts an item payload used, as QBO described them when this run began."""
        by_id = {a["Id"]: a for a in self.accounts().values()}
        out = []
        for field, label in (("IncomeAccountRef", "income"), ("ExpenseAccountRef", "expense"),
                             ("AssetAccountRef", "asset")):
            ref_id = (payload.get(field) or {}).get("value")
            if ref_id:
                a = by_id.get(ref_id, {})
                out.append(f"{label} {a.get('FullyQualifiedName', a.get('Name', '?'))!r} "
                           f"(Id {ref_id}, {a.get('AccountType')} / {a.get('AccountSubType')}"
                           f"{'' if a.get('Active', True) else ', inactive'})")
        return "; ".join(out)

    def _item_payload(self, rec: ItemRec, name: str, start: str) -> dict:
        f = rec.fields
        price_raw = f.get("price", "")
        price = None if price_raw.strip().endswith("%") else money(price_raw)
        payload = _clean({
            "Name": name,
            "Type": rec.qbo_type,
            "Description": _trim(f.get("description", ""), 4000),
            "PurchaseDesc": _trim(f.get("purchase_description", ""), 1000),
            "UnitPrice": float(price) if price is not None else None,
            "PurchaseCost": float(money(f.get("cost", "")) or 0) or None,
            "Sku": _trim(f.get("sku", ""), 100),
            "IncomeAccountRef": self.account_ref(
                f.get("account", ""), self.cfg.income_account, "income",
                INVENTORY_ACCOUNTS["account"] if rec.qbo_type == "Inventory" else None),
        })
        tax = _norm(f.get("tax_code", ""))
        if tax in ("tax", "non"):
            payload["Taxable"] = tax == "tax"
        if rec.qbo_type == "Inventory":
            qty = money(f.get("qty", "")) or Decimal(0)
            payload.update({
                "TrackQtyOnHand": True,
                "QtyOnHand": float(max(qty, Decimal(0))),
                "InvStartDate": start,
                "AssetAccountRef": self.account_ref(f.get("asset_account", ""),
                                                    self.cfg.asset_account, "inventory asset",
                                                    INVENTORY_ACCOUNTS["asset_account"]),
                "ExpenseAccountRef": self.account_ref(f.get("cogs_account", ""),
                                                      self.cfg.expense_account, "COGS",
                                                      INVENTORY_ACCOUNTS["cogs_account"]),
            })
        elif rec.qbo_type == "NonInventory" and f.get("cogs_account"):
            payload["ExpenseAccountRef"] = self.account_ref(f["cogs_account"],
                                                            self.cfg.expense_account, "expense")
        return payload

    # --- legacy item -----------------------------------------------------------
    def legacy_item_id(self) -> str:
        """The QBO item every invoice line uses: a Service item (QBO_LEGACY_ITEM, default
        "Incompatible Migrated Item") on an Income account (QBO_LEGACY_ACCOUNT, default "Legacy
        Migrated Data"). Both are created if missing; an inactive item is reactivated."""
        if getattr(self, "_legacy_item", None):
            return self._legacy_item
        acct_name, item_name = self.cfg.legacy_account.strip(), self.cfg.legacy_item.strip()
        acct = self.accounts().get(acct_name.lower())
        if not acct:
            acct = self.c.create("Account", {"Name": acct_name[:100], "AccountType": "Income",
                                             "AccountSubType": "SalesOfProductIncome"})
            self.accounts()[acct_name.lower()] = acct
            self._record("Account", acct_name, "created", acct["Id"],
                         "income account for migrated invoice lines")
        elif not acct.get("Active", True):
            acct = self.c.sparse_update("Account", {"Id": acct["Id"], "Name": acct["Name"],
                                                    "SyncToken": acct["SyncToken"], "Active": True})
            self._record("Account", acct_name, "reactivated", acct["Id"])
        found = self.c.query(f"SELECT * FROM Item WHERE Name = {q(item_name)} "
                             "AND Active IN (true, false)")
        if found:
            item = found[0]
            if item.get("Type") in ("Inventory", "Group", "Category"):
                raise QBOError(400, f"QBO already has an item named {item_name!r} of type "
                                    f"{item.get('Type')}; rename it or set QBO_LEGACY_ITEM.")
            if not item.get("Active", True):
                item = self.c.sparse_update("Item", {"Id": item["Id"], "Name": item["Name"],
                                                     "SyncToken": item["SyncToken"],
                                                     "Active": True})
                self._record("Item", item_name, "reactivated", item["Id"])
        else:
            item = self.c.create("Item", {
                "Name": item_name[:100], "Type": "Service", "Taxable": False,
                "Description": "Stands in for QuickBooks Desktop items on migrated invoices; "
                               "each line's description is the Desktop item name.",
                "IncomeAccountRef": {"value": acct["Id"]},
            })
            self._record("Item", item_name, "created", item["Id"],
                         f"the one item migrated invoices use, on {acct_name!r}")
        self._legacy_item = item["Id"]
        return self._legacy_item

    # --- invoices -------------------------------------------------------------
    def items_by_sku(self) -> dict[str, list[dict]]:
        """Active QBO products and services by SKU (case and outer spaces ignored)."""
        if getattr(self, "_by_sku", None) is None:
            self._by_sku = {}
            for item in self.c.query("SELECT * FROM Item WHERE Active = true"):
                sku = (item.get("Sku") or "").strip().lower()
                if sku and item.get("Type") not in ("Group", "Category"):
                    self._by_sku.setdefault(sku, []).append(item)
        return self._by_sku

    def _invoice_lines(self, rec: InvoiceRec, subtotals: set[str], stand_in: str,
                       notes: list[str], inventory: bool = True) -> list[dict]:
        """One QBO line per QBD line (Subtotal lines left out, since they repeat the lines
        above them), described by the QBD item name, plus a line for QBD's sales tax.
        A line whose SKU matches an active QBO product uses that product; any other line
        uses the stand-in item. With inventory=False, inventory products aren't used.
        Lines are non-taxable: QBD's tax is its own line, so QBO adds none."""
        def line(desc: str, amount: Decimal, item_id: str, qty=None, rate=None) -> dict:
            detail: dict = {"ItemRef": {"value": item_id}, "TaxCodeRef": {"value": "NON"}}
            if qty is not None and rate is not None and qty != 0 and \
                    (qty * rate).quantize(Decimal("0.01")) == amount:
                detail.update({"Qty": float(qty), "UnitPrice": float(rate)})
            return {"Amount": float(amount), "DetailType": "SalesItemLineDetail",
                    "Description": _trim(desc, 4000), "SalesItemLineDetail": detail}

        out, matched, unmatched, ambiguous = [], 0, set(), set()
        for ln in rec.lines:
            if ln.item.lower() in subtotals:
                continue
            item_id = stand_in
            if ln.sku:
                all_found = self.items_by_sku().get(ln.sku.lower(), [])
                found = [i for i in all_found if inventory or i.get("Type") != "Inventory"]
                if found:
                    item_id = found[0]["Id"]
                    matched += 1
                    if len(found) > 1:
                        ambiguous.add(ln.sku)
                elif not all_found:
                    unmatched.add(ln.sku)
            out.append(line(ln.item, ln.amount, item_id, ln.qty, ln.rate))
        if rec.sales_tax:
            out.append(line("Sales tax", rec.sales_tax, stand_in))
        if matched:
            notes.append(f"{matched} line(s) matched to QBO products by SKU")
        if unmatched:
            notes.append("no active QBO product with SKU " + ", ".join(sorted(unmatched))
                         + "; stand-in item used")
        if ambiguous:
            notes.append("several QBO products share SKU " + ", ".join(sorted(ambiguous))
                         + "; the first was used")
        return out

    def migrate_invoices(self, recs: list[InvoiceRec], limit: int | None = None,
                         subtotal_items: set[str] | None = None) -> None:
        """Create each invoice with one line on the legacy item for the invoice total
        (QBD lines plus QBD sales tax). The QBD lines are written to the memo, so no
        products are needed in QBO. `subtotal_items`: names of QBD Subtotal items, whose
        lines repeat other lines' amounts and are left out of the total."""
        done = self.s["invoices"]
        customers = self.s["customers"]
        subtotals = {n.lower() for n in (subtotal_items or set())}
        prefs = self.c.preferences()
        custom_numbers = bool(prefs.get("SalesFormsPrefs", {}).get("CustomTxnNumbers"))
        if not custom_numbers:
            print("  NOTE: 'Custom transaction numbers' is off in QBO, so QBO will assign its own "
                  "invoice numbers. The QBD number is kept in the invoice's memo. Turn it "
                  "on (Settings > Account and settings > Sales) to keep the original numbers.")
        existing: dict[str, str] = {}
        if custom_numbers:
            for inv in self.c.query("SELECT * FROM Invoice"):
                if inv.get("DocNumber"):
                    existing[f"{inv['DocNumber']}|{inv['CustomerRef']['value']}"] = inv["Id"]
        item_id = None
        # Invoices created by earlier runs that still need their QBD payment recorded.
        unpaid_earlier = [r for r in recs if r.key in done and r.key not in self.s["payments"]
                          and _paid_amount(r, _legacy_total(r, subtotals)) > 0]
        if unpaid_earlier:
            balances = {i["Id"]: Decimal(str(i.get("Balance", 0)))
                        for i in self.c.query("SELECT * FROM Invoice")}
            for r in unpaid_earlier:
                self._record_payment(r, done[r.key], _legacy_total(r, subtotals),
                                     balances.get(done[r.key]))

        created_n = 0
        for rec in recs:
            if limit is not None and created_n >= limit:
                break
            key = rec.key
            if key in done:
                self._count("already migrated")
                continue
            cust_id = customers.get(rec.customer)
            if not cust_id:
                self._record("Invoice", key, "failed",
                             msg=f"customer {rec.customer!r} was not migrated")
                continue
            if rec.num and f"{rec.num}|{cust_id}" in existing:
                done[key] = existing[f"{rec.num}|{cust_id}"]
                self._record("Invoice", key, "matched existing", done[key])
                self.s.save()
                continue
            total = _legacy_total(rec, subtotals)
            if total < 0:
                self._record("Invoice", key, "failed",
                             msg=f"total {total} is negative; QBO invoices can't be (it would "
                                 "be a credit memo)")
                continue
            if item_id is None:
                try:
                    item_id = self.legacy_item_id()
                except QBOError as e:
                    self._record("Invoice", key, "failed",
                                 msg=f"setting up the {self.cfg.legacy_item!r} item: {e.summary()}")
                    return
            header = (f"Migrated from QuickBooks Desktop invoice #{rec.num}" if rec.num
                      else "Migrated from QuickBooks Desktop invoice (no number in QBD)")
            details = _invoice_details(rec, subtotals)
            private = _memo_text(header, rec, details)
            sku_notes: list[str] = []
            payload = _clean({
                "CustomerRef": {"value": cust_id},
                "Line": self._invoice_lines(rec, subtotals, item_id, sku_notes),
                "TxnDate": rec.date,
                "DueDate": rec.due_date,
                "ShipDate": rec.ship_date,
                "DocNumber": _trim(rec.num, 21) if custom_numbers else None,
                # Statement memo only (hidden from the customer), not the note to customer.
                "PrivateNote": private,
            })
            term = self.term_id(rec.terms)
            if term:
                payload["SalesTermRef"] = {"value": term}
            try:
                try:
                    created = self.c.create("Invoice", payload)
                except QBOError as e:
                    if "6270" not in e.codes:
                        raise
                    # An inventory product matched by SKU starts after the invoice date:
                    # put those lines on the stand-in item instead.
                    sku_notes = []
                    payload["Line"] = self._invoice_lines(rec, subtotals, item_id,
                                                          sku_notes, inventory=False)
                    sku_notes.append("inventory products matched by SKU start after the "
                                     "invoice date, so their lines use the stand-in item")
                    created = self.c.create("Invoice", payload)
            except QBOError as e:
                self._record("Invoice", key, "failed", msg=e.summary())
                continue
            done[key] = created["Id"]
            created_n += 1
            notes = [f"{len(rec.lines)} QBD line(s) in the memo"] + sku_notes
            if Decimal(str(created.get("TotalAmt", 0))) != total:
                notes.append(f"QBO total {created.get('TotalAmt')} vs QBD {total}")
            self._record("Invoice", key, "created", created["Id"], "; ".join(notes))
            self.s.save()
            self._record_payment(rec, created["Id"], total,
                                 Decimal(str(created.get("Balance", created.get("TotalAmt", 0)))))

    def _record_payment(self, rec: InvoiceRec, invoice_id: str, total: Decimal,
                        balance: Decimal | None) -> None:
        """Receive a payment in QBO for what was paid on the invoice in QBD, so a paid
        QBD invoice shows as paid (and a partly paid one keeps only its open balance).
        QBD's payment dates aren't in the extract, so the payment is dated with the
        invoice date."""
        amount = _paid_amount(rec, total)
        if balance is not None:
            amount = min(amount, balance)
        if amount <= 0:
            return
        payload = _clean({
            "CustomerRef": {"value": self.s["customers"][rec.customer]},
            "TotalAmt": float(amount),
            "TxnDate": rec.date,
            "PrivateNote": _trim(
                f"Recorded by the migration: QuickBooks Desktop invoice "
                f"{'#' + rec.num if rec.num else '(no number)'} was "
                f"{'paid' if amount >= total else 'partly paid'}. The QBD payment date isn't "
                f"known; dated with the invoice.", 4000),
            "Line": [{"Amount": float(amount),
                      "LinkedTxn": [{"TxnId": invoice_id, "TxnType": "Invoice"}]}],
        })
        if self.cfg.payment_account:
            acct = self.accounts().get(self.cfg.payment_account.lower())
            if not acct:
                self._record("Payment", rec.key, "failed", msg=f"QBO_PAYMENT_DEPOSIT_ACCOUNT "
                             f"{self.cfg.payment_account!r} is not in QBO")
                return
            payload["DepositToAccountRef"] = {"value": acct["Id"]}
        try:
            created = self.c.create("Payment", payload)
        except QBOError as e:
            self._record("Payment", rec.key, "failed", msg=e.summary())
            return
        self.s["payments"][rec.key] = created["Id"]
        self._record("Payment", rec.key, "created", created["Id"],
                     f"{amount} applied to invoice {invoice_id}"
                     + ("" if amount >= total else f"; open balance {total - amount}"))
        self.s.save()

    # --- finalize ---------------------------------------------------------------
    def deactivate_inactive(self) -> None:
        """Mark records that were inactive in QBD as inactive in QBO.

        Run after invoices, because QBO rejects transactions that reference
        inactive customers or items.
        """
        pending = self.s["deactivate"]
        for ref, src in list(pending.items()):
            entity, qbo_id = ref.split(":", 1)
            try:
                obj = self.c.read(entity, qbo_id)
                self.c.sparse_update(entity, {"Id": qbo_id, "SyncToken": obj["SyncToken"],
                                              "Active": False,
                                              **({"Name": obj["Name"]} if entity in ("Item", "Account") else {})})
            except QBOError as e:
                self._record(entity, src, "failed", qbo_id, f"deactivate: {e.summary()}")
                continue
            del pending[ref]
            self._record(entity, src, "deactivated", qbo_id)
            self.s.save()


def _is_active(fields: dict) -> bool:
    return _norm(fields.get("active", "")) not in ("inactive", "no", "false", "0", "n")


def _legacy_total(rec: InvoiceRec, subtotals: set[str]) -> Decimal:
    """Invoice total: QBD lines (without Subtotal lines) plus QBD sales tax."""
    counted = [ln for ln in rec.lines if ln.item.lower() not in subtotals]
    return (sum((ln.amount for ln in counted), Decimal("0")) + rec.sales_tax) \
        .quantize(Decimal("0.01"))


def _paid_amount(rec: InvoiceRec, total: Decimal) -> Decimal:
    """How much of the invoice was paid in QBD: all of it if QBD marks it paid, else
    the total less QBD's open balance."""
    if total <= 0:
        return Decimal("0")
    if rec.paid:
        return total
    if rec.open_balance is None:
        return Decimal("0")
    return max(Decimal("0"), min(total, total - rec.open_balance)).quantize(Decimal("0.01"))


def _amount(d: Decimal | None) -> str:
    return "" if d is None else f"{d:,.2f}"


def _invoice_details(rec: InvoiceRec, subtotals: set[str]) -> list[str]:
    """One text line per QBD invoice line, then sales tax and total."""
    out = []
    for ln in rec.lines:
        parts = [ln.item]
        if ln.description and ln.description.strip() != ln.item:
            parts.append(" ".join(ln.description.split()))
        if ln.qty is not None:
            qty = f"{ln.qty.normalize():f}"
            parts.append(f"{qty} @ {ln.rate_text}" if ln.rate_text else f"qty {qty}")
        elif ln.rate_text:
            parts.append(f"@ {ln.rate_text}")
        sub = " (subtotal, not added)" if ln.item.lower() in subtotals else ""
        out.append(" - ".join(parts) + f" = {_amount(ln.amount)}{sub}")
    if rec.sales_tax:
        out.append(f"Sales tax = {_amount(rec.sales_tax)}")
    return out


def _memo_text(header: str, rec: InvoiceRec, details: list[str]) -> str:
    """The statement memo (QBO's private note, up to 4000 characters)."""
    extra = []
    if rec.po:
        extra.append(f"P.O. #{rec.po}")
    if rec.memo:
        extra.append(f"Memo: {rec.memo}")

    def fit(limit: int) -> str:
        head = [header] + extra
        lines = list(details)
        while True:
            dropped = len(details) - len(lines)
            tail = [f"... {dropped} more line(s)"] if dropped else []
            text = "\n".join(head + lines + tail)
            if len(text) <= limit or not lines:
                return text[:limit]
            lines.pop()

    return fit(4000)
