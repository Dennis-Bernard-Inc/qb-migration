# DB Pro Accounting Migration

Moves **Customers (including jobs)**, **Products & Services** and **Invoices** from
QuickBooks Desktop Enterprise into QuickBooks Online, using CSV exports from Desktop
and the QuickBooks Online Accounting API.

Intuit app: **DB Pro Accounting Migration**, in the *QB Enterprise To Online Migration*
workspace. Scope: `com.intuit.quickbooks.accounting`.

## 1. Setup

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env     # then paste the client secret from the app's Keys page
```

The app's redirect URIs must include `http://localhost:8000/callback`.

## 2. Export from QuickBooks Desktop Enterprise

Save the three exports as CSV (e.g. into `exports/`, which is git-ignored):

| File | Where in QBD |
|---|---|
| `customers.csv` | Customer Center → Excel → **Export Customer List**. Include inactive customers if you want them carried over. |
| `items.csv` | Lists → Item List → Excel → **Export all Items**. |
| `invoices.csv` | Reports → Custom Reports → **Transaction Detail**. Filters: *Transaction Type = Invoice*, *Detail Level = All except summary*, and your date range. Columns: Type, Date, Num, Name, Memo, Item, Item Description, Qty, Sales Price, Amount, Due Date, Terms, Sales Tax Code. Then Excel → Create New Worksheet → **CSV**. |

Column headers are matched loosely (see `qbmigrate/sources.py`), so the stock exports
work as-is. The `samples/` folder shows the expected shapes.

## 3. Run

```bash
python -m qbmigrate validate --customers exports/customers.csv --items exports/items.csv --invoices exports/invoices.csv
python -m qbmigrate auth          # opens the browser and asks you to pick the QBO company
python -m qbmigrate check         # shows company, invoice numbering and inventory settings, and default accounts
python -m qbmigrate customers exports/customers.csv
python -m qbmigrate items exports/items.csv --inventory-start-date 2026-11-30
python -m qbmigrate invoices exports/invoices.csv --limit 5   # trial run, check them in QBO
python -m qbmigrate invoices exports/invoices.csv
python -m qbmigrate finalize      # deactivates records that were inactive in QBD
```

Or in one go: `python -m qbmigrate all --customers ... --items ... --invoices ...`.

Every step can be re-run safely. Created records are tracked in
`migration_state/<realmId>/id_map.json`. Records that already exist in QBO with the
same name, or the same invoice number for the same customer, are matched rather than
duplicated. Every action is written to `migration_state/<realmId>/report.csv`.

## How Desktop data maps to Online

* **Customer:Job hierarchy** becomes QBO sub-customers (`Job` + `ParentRef`). If a name
  clashes with an existing customer, vendor or employee, it falls back to
  `Parent - Job` or `Name (Customer)`. The report records the change.
* **Item types:** Service and Other Charge become *Service*. Inventory Part and Assembly
  become *Inventory*. Non-inventory Part becomes *NonInventory*. Discount becomes
  *Service* (negative lines are kept). Group, Subtotal, Payment and Sales Tax items are
  not migrated, and their invoice lines are dropped.
* **Sub-items** `Parent:Child` become `Parent - Child`, because QBO item names can't
  contain `:`.
* **Accounts:** the QBD account on each item is used when an account of that name
  exists in QBO. Otherwise the `QBO_*_ACCOUNT` defaults apply.
* **Invoice numbers** are kept only if *Custom transaction numbers* is on in QBO.
  The original number is always written to the invoice's private note.
* **Sales tax:** QBD tax lines are dropped and QBO calculates tax from each line's
  `TAX`/`NON` code. Where totals differ, the report lists both the QBO and QBD totals.

## Known limits (plan for these)

* **Payments aren't migrated**, so every migrated invoice opens as *unpaid* in QBO.
  Migrate open invoices only, or add payment migration (next step), or A/R and
  customer balances will be overstated.
* Inventory quantities are set as of `--inventory-start-date` at QBD cost. This
  requires QBO Plus or Advanced with inventory tracking turned on.
* The keys in use are **development (sandbox)** keys. Production keys come from the
  app's production-readiness review in the Intuit Developer Portal. Afterwards, set
  `QBO_ENV=production`, use the production client ID and secret, and re-run `auth`.
