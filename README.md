# DB Pro Accounting Migration

Moves **Customers (including jobs)**, **Products & Services** and **Invoices** (plus the
accounts the items use) from
QuickBooks Desktop Enterprise into QuickBooks Online. It extracts CSV files from Desktop
with the QuickBooks SDK, then loads them through the QuickBooks Online Accounting API.

Intuit app: **DB Pro Accounting Migration**, in the *QB Enterprise To Online Migration*
workspace. Scope: `com.intuit.quickbooks.accounting`.

## 1. Setup

On Windows (the computer with QuickBooks Desktop, if you'll use `extract`):

```bash
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env     # then fill in the client ID and secret from the app's Keys page
```

On macOS/Linux, use `python3 -m venv .venv && . .venv/bin/activate` and `cp`.

The app's redirect URIs must include `http://localhost:8000/callback`.

**Help:** `python -m qbmigrate -h` (or `--help`, or no command at all) lists every
command in the order you use them. `python -m qbmigrate <command> -h` shows all the
options for one command.

## 2. Extract from QuickBooks Desktop Enterprise

`extract` reads the company file through the QuickBooks SDK and writes
`accounts.csv`, `customers.csv`, `items.csv` and `invoices.csv` to the **`exports`** folder inside this
application folder (`qb-migration\exports\`). The folder is git-ignored, so customer
data is never committed.
Run it on the Windows computer where QuickBooks Desktop is installed:

1. Open QuickBooks Desktop and the company file.
2. **First time only:** log in as **Admin** in **single-user mode**. When you run
   `extract`, QuickBooks shows an *Application Certificate* dialog for
   "DB Pro Accounting Migration". Choose **Yes, always; allow access even if
   QuickBooks is not running**, and log in as Admin. After that, any user and
   multi-user mode work.
3. Run:

```bash
python -m qbmigrate extract                    # everything (the default)
python -m qbmigrate extract --invoices open    # only unpaid invoices (see "Known limits")
python -m qbmigrate extract --invoices-from 01/01/2025 --invoices-to 11/30/2026
python -m qbmigrate extract --limit 25         # a small sample of each file, for a trial run
python -m qbmigrate extract --accounts-only    # only accounts.csv; the other files are left alone
```

**Filters.** Each file has its own date range and limit. With no filters, everything
is extracted. Dates are inclusive and can be written as `YYYY-MM-DD` or `MM/DD/YYYY`.

| File | Date range (filters on) | Limit |
|---|---|---|
| `customers.csv` | `--customers-from` / `--customers-to` (date created) | `--customers-limit N` |
| `items.csv` | `--items-from` / `--items-to` (date created) | `--items-limit N` |
| `invoices.csv` | `--invoices-from` / `--invoices-to` (invoice date) | `--invoices-limit N` (invoices, not lines) |

`--limit N` applies to all three files unless a per-file limit is given.

`--items-overwrite-date DATE` writes that date as **Date Created** for every item in
`items.csv`, instead of each item's QuickBooks creation date. It affects items only.
`--items-from` / `--items-to` still choose items by their real creation date.
`--from-date` and `--to-date` still work as aliases for the invoice range. Limits take
the first N records in QuickBooks' order. Customers or items with no creation date
recorded are left out whenever a date range is set for that file.

Invoices can only migrate if their customer and items are migrated too. If the
customer or item filters leave out records that extracted invoices use, `extract`
warns you, and `validate` lists them.

Other options: `--output-dir`, `--company-file "C:\path\Company.qbw"` (default: the file
open in QuickBooks), and `--qbxml-version` (default: the newest version your QuickBooks
supports).

What's extracted:

* **The chart of accounts**, active and inactive, every time (the filters don't apply).
  Columns: active status, full name (`Parent:Sub-account`), type, account number,
  description, parent, special account type, balance, dates and ListID.
* **Customers and jobs**, active and inactive, as `Customer:Job` full names, with
  contacts, addresses, terms, notes and balances.
* **Items** of every type, with income accounts, prices, costs, quantity on hand and
  **SKU** (Desktop's *Manufacturer's Part Number*; this column used to be called *MPN*).
  There are no COGS or asset account columns: inventory items get the
  `QBO_EXPENSE_ACCOUNT` and `QBO_ASSET_ACCOUNT` accounts in QBO. An `items.csv` that has
  `COGS Account` / `Asset Account` columns (for example an older extract or a manual
  export) is still read and used.
* **Invoices** with their lines; each line's **SKU** column holds the item's
  Manufacturer's Part Number (blank for items without one, and possibly for items left
  out by `--items-limit`). Group items are expanded into their member lines,
  and description-only lines are left out. Each row carries QuickBooks' transaction ID,
  so invoices without an invoice number still migrate (QBO assigns the number).

If `extract` reports *Class not registered*, this Python can't load the QuickBooks SDK
request processor. Many QuickBooks versions ship it as 32-bit only: install the
32-bit build of Python (or the QuickBooks SDK) and try again.

**Manual alternative:** you can also export the files by hand from Desktop and save
them in the same folder. Use *Reports → List → Account Listing → Excel → CSV* (saved as
`accounts.csv`), *Customer Center → Excel → Export Customer List*,
*Item List → Excel → Export all Items*, and a *Transaction Detail* report filtered to
invoices (*Detail Level = All except summary*).

## 3. Migrate to QuickBooks Online

This step can run on any computer that has the CSV files. The commands read from
the `exports` folder unless you pass a file path. To migrate from another computer,
copy the `exports` folder into that computer's copy of the application.

```bash
python -m qbmigrate validate      # offline check of the CSV files (accounts.csv too, if present)
python -m qbmigrate auth          # opens the browser and asks you to pick the QBO company
python -m qbmigrate check         # shows company, invoice numbering and inventory settings, and default accounts
python -m qbmigrate customers
python -m qbmigrate invoices --limit 5   # trial run, check them in QBO
python -m qbmigrate invoices
python -m qbmigrate finalize      # deactivates records that were inactive in QBD
```

Or in one go: `python -m qbmigrate all`.

Every step can be re-run safely. Created records are tracked in
`migration_state/<realmId>/id_map.json`. Records that already exist in QBO with the
same name, or the same invoice number for the same customer, are matched rather than
duplicated. Every action is written to `migration_state/<realmId>/report.csv`.

## How Desktop data maps to Online

* **Invoices** don't use Desktop's products. Every invoice line uses one Service item,
  **Incompatible Migrated Item**, whose income account is **Legacy Migrated Data** (an
  Income account). Both are created the first time `invoices` runs; set
  `QBO_LEGACY_ITEM` / `QBO_LEGACY_ACCOUNT` in `.env` to use other names. Each Desktop line
  becomes one line with the Desktop item name as its description and the line's
  quantity, rate and amount. If the line has a **SKU** (the *SKU* column of
  `invoices.csv`) and an active QBO product or service has the same SKU (case and outer
  spaces ignored), the line uses that product; otherwise it uses the stand-in item. If a
  matched product is an inventory item whose start date is after the invoice date, QBO
  rejects the invoice (error 6270), so it is sent again with those lines on the stand-in
  item. The report notes how many lines matched by SKU and which SKUs had no product. Desktop's sales tax (*Invoice Sales Tax*) becomes one
  more line, "Sales tax". Subtotal lines are left out, since they only repeat the lines
  above them (Subtotal items are found in `items.csv`). All lines are non-taxable, so QBO
  adds no tax of its own and the total matches Desktop's. The Desktop lines (item,
  description, quantity, rate, amount), sales tax, P.O. number, memo and invoice number
  also go in the invoice's *memo on statement*, which the customer doesn't see (QBO's
  private note, up to 4,000 characters); the note to customer is left empty. For longer
  invoices the last lines are left out of the memo and it says how many. An invoice whose
  total is negative fails, since QBO would need a credit memo. No products or services
  are migrated, so `accounts` and `items` aren't needed, and `all` doesn't run them.
* **Paid status:** for each invoice that was paid in Desktop (*Paid* = Yes), `invoices`
  records a payment in QBO for the invoice total, so it shows as paid, not overdue. A
  partly paid invoice gets a payment for the total less Desktop's *Open Balance*, so the
  same balance stays open. The extract doesn't hold Desktop's payment dates, so each
  payment is dated with its invoice, and its memo says it was recorded by the migration.
  Payments go to Undeposited Funds, or to `QBO_PAYMENT_DEPOSIT_ACCOUNT` if set. Invoices
  migrated before this was added get their payments on the next `invoices` run. No products or services
  are migrated, so `accounts` and `items` aren't needed, and `all` doesn't run them.

* **Customer:Job hierarchy** becomes QBO sub-customers (`Job` + `ParentRef`). If a name
  clashes with an existing customer, vendor or employee, it falls back to
  `Parent - Job` or `Name (Customer)`. The report records the change.
* The rest of this section is about `accounts` and `items`, which invoices no longer need.
* **Item types:** Service and Other Charge become *Service*. Inventory Part and Assembly
  become *Inventory*. Non-inventory Part becomes *NonInventory*. Discount becomes
  *Service* (negative lines are kept). Group, Subtotal, Payment and Sales Tax items are
  not migrated, and their invoice lines are dropped.
* **Sub-items** `Parent:Child` become `Parent - Child`, because QBO item names can't
  contain `:`.
* **Accounts:** the QBD account on each item is used when an account with the same
  full name (`Parent:Sub-account`) exists in QBO. Short names alone are never matched,
  so accounts that share a name under different parents, even with different types,
  stay separate. Otherwise the `QBO_*_ACCOUNT` defaults apply. Run `accounts` before
  `items` to create the missing ones from `accounts.csv`:
  * By default it creates only the accounts that `items.csv` uses (income, COGS and
    asset accounts of items that migrate), plus their parent accounts. `--all` creates
    the whole chart of accounts; accounts inactive in QBD are then made inactive by
    `finalize`, unless items use them.
  * An account that already exists in QBO under the same full name is matched, not
    duplicated. The report notes when its QBO type differs from the QBD type.
  * Sub-accounts stay sub-accounts. QBD types map to the QBO type of the same name,
    with a general detail type (for example Income → *Sales of Product Income*).
    QBO only accepts *Income / Sales of Product Income* as an inventory item's income
    account, *Other Current Asset / Inventory* as its asset account and *Cost of Goods Sold /
    Supplies & Materials - COGS* as its expense (COGS) account, so accounts that
    inventory items use are created with those types, and existing ones that have the
    right type but another detail type are changed to it (the report lists each change).
    Desktop lets an inventory item use an account of any type (components often have
    *Cost of Goods Sold* as their income account); QBO doesn't. Those items get the
    `QBO_INCOME_ACCOUNT` (default *Sales of Product Income*) instead, and the report says so
    for each item. The account itself is created or kept with its Desktop type.
  * When there are inventory items, `accounts` also creates the `QBO_INCOME_ACCOUNT`,
    `QBO_EXPENSE_ACCOUNT` and `QBO_ASSET_ACCOUNT` accounts if QBO doesn't have them (a new
    company may not), with the types inventory items need. QBD's Inventory Asset account also gets the
    *Inventory* detail type. Accounts Receivable, Accounts Payable and
    non-posting accounts are skipped, because QBO has its own.
  * `validate` checks `accounts.csv` first: unknown types, sub-accounts without their
    parent or of a different type than their parent, repeated names and numbers, and
    names QBO will shorten.
  * Account numbers are kept. If QBO refuses one (account numbers turned off, or the
    number already used), the account is created without it and the report says so.
* **Invoice numbers** are kept only if *Custom transaction numbers* is on in QBO.
  The original number is always written to the invoice's memo.

## Known limits (plan for these)

* **Payments** are recorded from Desktop's paid status and open balance, not copied
  one by one: dates, payment methods and the deposit each payment went into aren't
  carried over.
* Inventory quantities are set as of `--inventory-start-date` at QBD cost. This
  requires QBO Plus or Advanced with inventory tracking turned on.
* The keys in use are **development (sandbox)** keys. Production keys come from the
  app's production-readiness review in the Intuit Developer Portal. Afterwards, set
  `QBO_ENV=production`, use the production client ID and secret, and re-run `auth`.
