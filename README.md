# KKG Enterprise OS

A billing, stock and customer-credit system for **Kisan Khidmat Ghar**, an agri-input shop in Chakoora, Pulwama (J&K). Built as a single-file [Streamlit](https://streamlit.io) app on SQLite, designed to run on the shop's own computer.

Farmers buy fertiliser, pesticide and seed on credit and pay at harvest. This app keeps that ledger accurate, tracks batches and expiry dates, and produces GST-ready bills.

## Features

| Area | What it does |
|---|---|
| **POS** | Cart-based billing, partial payment, automatic credit for the balance, credit-limit check before every sale |
| **Bills** | Numbered invoices (`KKG/2026-27/0001`), printable / save-as-PDF, one-click WhatsApp message with the bill |
| **Returns and voids** | Partial returns restock the original batch and reduce the customer's balance first; whole-bill voids need a reason and are logged |
| **Sales history** | Filter bills by date, customer, bill number; itemised purchase search and running account ledger per customer |
| **Inventory** | Products with HSN and GST rate; stock received by batch with expiry; earliest-expiry-first selling; expired batches blocked |
| **Credit** | Customer credit limits, payment collection, outstanding balance everywhere it matters |
| **Reports** | Sales, returns, expenses and net profit for any period; GST summary (CGST + SGST); 9-sheet Excel export |
| **Backups** | Automatic verified backup every 12 hours, manual backup, optional copy to a second folder (cloud-synced or pen drive) |
| **Security** | Salted PBKDF2 passwords, admin / staff roles, audit log of every sale, return, void and setting change |

Prices are treated as **GST-inclusive**. Bills show "TAX INVOICE" only when a GSTIN is set in Shop settings.

## Quick start (on the shop computer)

Requires Python 3.9 or newer.

```bash
git clone https://github.com/bhatsaqibU/kkg-erp-live.git
cd kkg-erp-live
python -m venv .venv
# Windows:  .venv\Scripts\activate      Mac/Linux:  source .venv/bin/activate
pip install -r requirements.txt
streamlit run kkg_erp.py
```

The app opens at `http://localhost:8501`.

### First login

There is no default username or password. On first run the app shows a **First-time setup** screen where you create the admin account. Then:

1. **Shop settings**: enter shop name, phone, address, GSTIN and licence number (printed on bills).
2. **Inventory > Add / edit product**: add products with HSN code and GST rate.
3. **Inventory > Receive stock**: add each batch with its batch number and expiry date.
4. **Customers**: add customers with a credit limit.
5. **Users**: create staff accounts.
6. **Backup**: set a second backup folder (see below).

### Roles

| | Admin | Staff |
|---|:-:|:-:|
| POS, Sales history, Customers, Collect payment, Inventory (view) | yes | yes |
| Void bills | any bill | today's bills only |
| Dashboard, Expenses, Reports and export, Backup, Shop settings, Users, Audit log | yes | no |
| Add / edit products, receive stock, adjust batches | yes | no |

## Your data and backups

Everything is stored in one file, `kkg_enterprise.db`, created next to `kkg_erp.py`.

- Automatic backups go to the `backups/` folder every 12 hours (the last 30 are kept).
- **Set a second folder** on the Backup page, pointing to a Google Drive / OneDrive / Dropbox sync folder or a pen drive. A backup in the same folder as the database does not protect you from a dead or stolen laptop.
- To restore: close the app, copy a backup file next to `kkg_erp.py`, rename it to `kkg_enterprise.db`, start the app again.

> **Never commit the database or backups to GitHub.** They contain customer names, phone numbers, balances and password hashes. The included `.gitignore` blocks them.

## Hosting

This app is built for a **single shop computer**. If you deploy it to a cloud host, be aware:

- Free hosts such as **Streamlit Community Cloud** have a temporary filesystem: the SQLite file and `backups/` are **erased on restart or redeploy**. Do not run the real credit ledger there.
- For a hosted, always-on setup you would need a persistent database (for example managed PostgreSQL) and code changes to use it.
- If you host it on the internet, use strong passwords and HTTPS, and keep the repository private.

## Project layout

```
kkg-erp-live/
├── kkg_erp.py          # the whole app (database, business logic, UI)
├── requirements.txt    # streamlit, pandas, openpyxl
├── .streamlit/
│   └── config.toml     # light theme matching the app design
├── .gitignore
└── README.md
```

Inside `kkg_erp.py`: database engine and migrations, backup scheduler, finance engine, atomic sale / return / void functions, invoice builder, Excel export, then the UI pages and router.

## How the important rules work

- **Atomic sales:** a sale, its stock deduction and its invoice number are written in one database transaction. If anything fails, nothing is saved.
- **Batch selling (FEFO):** each sale takes stock from the batch that expires first. Expired batches are never sold.
- **Credit:** a customer's balance is credit given on bills minus payments received (return credits count as payments). A sale that would exceed the credit limit is blocked.
- **Profit:** per-item selling price minus the cost of the batch it came from, minus returns, minus expenses.
- **Upgrades:** older databases are migrated automatically on start; existing stock becomes an `OPENING` batch.

## Known limitations

- No GST credit notes (returns are subtracted in the GST summary instead).
- No bill-level discounts or supplier purchase orders yet.
- One shop, one database file; not designed for several shops syncing together.

## Tech stack

Python, Streamlit, SQLite, pandas, openpyxl.

## Author

Built by [Saqib](https://github.com/bhatsaqibU) for Kisan Khidmat Ghar, Chakoora.
