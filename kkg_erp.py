# =========================================================
# KKG ENTERPRISE OS — 
# Bills + WhatsApp, returns/voids, sales history, Excel export,
# GST + batch/expiry tracking, automatic backups, new UI.
# Run:  streamlit run kkg_erp.py
# =========================================================

import datetime
import glob
import hashlib
import hmac
import html as htmllib
import io
import logging
import os
import shutil
import sqlite3
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

# =========================================================
# CONFIG
# =========================================================

st.set_page_config(page_title="KKG Enterprise OS", page_icon="🌿", layout="wide")

DB_FILE = "kkg_enterprise.db"
BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_FILE)), "backups")

META = {"brand": "Kisan Khidmat Ghar", "location": "Chakoora Pulwama", "currency": "₹"}
ROLES = ["admin", "staff"]
GST_RATES = [0.0, 5.0, 12.0, 18.0, 28.0]
EXPIRY_WARN_DAYS = 60

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("kkg")


def money(v) -> str:
    return f"{META['currency']}{float(v or 0):,.2f}"


def today_str() -> str:
    return str(datetime.date.today())


def esc(v) -> str:
    return htmllib.escape(str(v if v is not None else ""))


def fin_year(d=None) -> str:
    d = d or datetime.date.today()
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y}-{(y + 1) % 100:02d}"


# =========================================================
# DATABASE ENGINE
# =========================================================

@st.cache_resource
def _get_connection():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class EnterpriseDB:

    def __init__(self):
        self.conn = _get_connection()
        self.lock = threading.RLock()

    def run(self, query, params=(), fetch=False):
        with self.lock:
            try:
                cur = self.conn.execute(query, params)
                if fetch:
                    cols = [c[0] for c in cur.description]
                    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                    cur.close()
                    return rows
                cur.close()
                return True
            except Exception:
                log.exception("DB ERROR: %s | %s", query, params)
                return [] if fetch else False

    @contextmanager
    def transaction(self):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise


db = EnterpriseDB()


def qdf(query, params=(), cols=None) -> pd.DataFrame:
    rows = db.run(query, params, True)
    if rows:
        return pd.DataFrame(rows)
    return pd.DataFrame(columns=cols or [])


# =========================================================
# SCHEMA + MIGRATIONS
# =========================================================

def add_column(table, col, ddl):
    cols = [r["name"] for r in db.run(f"PRAGMA table_info({table})", fetch=True)]
    if col not in cols:
        db.run(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_schema():
    stmts = [
        """CREATE TABLE IF NOT EXISTS users(
            username TEXT PRIMARY KEY, password TEXT NOT NULL, role TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS products(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            price REAL NOT NULL, cost REAL NOT NULL, stock INTEGER NOT NULL,
            min_stock INTEGER NOT NULL DEFAULT 5)""",
        """CREATE TABLE IF NOT EXISTS customers(
            phone TEXT PRIMARY KEY, name TEXT NOT NULL, credit_limit REAL NOT NULL, joined TEXT)""",
        """CREATE TABLE IF NOT EXISTS transactions(
            id TEXT PRIMARY KEY, phone TEXT, total REAL, paid REAL, due REAL,
            type TEXT, created TEXT)""",
        """CREATE TABLE IF NOT EXISTS tx_items(
            id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id TEXT, product TEXT,
            qty INTEGER, price REAL, cost REAL, product_id INTEGER)""",
        """CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT NOT NULL,
            amount REAL NOT NULL, note TEXT, created TEXT)""",
        """CREATE TABLE IF NOT EXISTS expenses(
            id INTEGER PRIMARY KEY AUTOINCREMENT, amount REAL, category TEXT, created TEXT)""",
        """CREATE TABLE IF NOT EXISTS audit(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, action TEXT,
            details TEXT, created TEXT)""",
        """CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)""",
        """CREATE TABLE IF NOT EXISTS product_batches(
            id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL,
            batch_no TEXT NOT NULL, expiry TEXT, qty INTEGER NOT NULL DEFAULT 0,
            cost REAL, received TEXT, supplier TEXT)""",
        """CREATE TABLE IF NOT EXISTS returns(
            id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id TEXT, item_id INTEGER,
            product_id INTEGER, batch_id INTEGER, qty INTEGER, price REAL, cost REAL,
            refund_credit REAL, refund_cash REAL, reason TEXT, user TEXT, created TEXT)""",
    ]
    for s in stmts:
        db.run(s)

    # --- migrations for databases created by earlier versions ---
    add_column("tx_items", "product_id", "INTEGER")
    add_column("tx_items", "batch_id", "INTEGER")
    add_column("tx_items", "batch_no", "TEXT")
    add_column("tx_items", "hsn", "TEXT")
    add_column("tx_items", "gst_rate", "REAL DEFAULT 0")
    add_column("products", "hsn", "TEXT")
    add_column("products", "gst_rate", "REAL DEFAULT 0")
    add_column("products", "unit", "TEXT DEFAULT 'pcs'")
    add_column("transactions", "invoice_no", "TEXT")
    add_column("transactions", "void_reason", "TEXT")
    add_column("transactions", "voided_by", "TEXT")
    add_column("transactions", "voided_at", "TEXT")

    db.run("CREATE UNIQUE INDEX IF NOT EXISTS idx_products_name ON products(name COLLATE NOCASE)")
    db.run("CREATE INDEX IF NOT EXISTS idx_tx_phone ON transactions(phone)")
    db.run("CREATE INDEX IF NOT EXISTS idx_pay_phone ON payments(phone)")
    db.run("CREATE INDEX IF NOT EXISTS idx_batch_prod ON product_batches(product_id)")
    db.run("CREATE INDEX IF NOT EXISTS idx_items_tx ON tx_items(tx_id)")

    # Existing stock becomes an 'OPENING' batch (no expiry known)
    db.run("""INSERT INTO product_batches(product_id,batch_no,expiry,qty,cost,received,supplier)
              SELECT p.id,'OPENING',NULL,p.stock,p.cost,date('now'),'' FROM products p
              WHERE p.stock>0 AND NOT EXISTS
                (SELECT 1 FROM product_batches b WHERE b.product_id=p.id)""")


init_schema()

# =========================================================
# SETTINGS
# =========================================================

DEFAULT_SETTINGS = {
    "shop_name": META["brand"],
    "address": "Chakoora, Pulwama, Jammu & Kashmir",
    "phone": "9622749245",
    "gstin": "",
    "licence": "",
    "footer": "Thank you for your business.",
    "backup_dir2": "",
}


def get_setting(key):
    rows = db.run("SELECT value FROM settings WHERE key=?", (key,), True)
    if rows:
        return rows[0]["value"]
    return DEFAULT_SETTINGS.get(key, "")


def set_setting(key, value):
    return db.run("INSERT INTO settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


# =========================================================
# SECURITY + AUDIT
# =========================================================

def hash_pass(password: str, salt: str = None) -> str:
    salt = salt or os.urandom(16).hex()
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()
    return f"pbkdf2${salt}${h}"


def verify_pass(password: str, stored: str) -> bool:
    if stored.startswith("pbkdf2$"):
        _, salt, _h = stored.split("$")
        return hmac.compare_digest(hash_pass(password, salt), stored)
    return hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), stored)


def audit(action, details):
    user = st.session_state.get("user", "system")
    db.run("INSERT INTO audit(user, action, details, created) VALUES(?,?,?,?)",
           (user, action, str(details), str(datetime.datetime.now())))


def require_role(*roles) -> bool:
    if st.session_state.get("role") in roles:
        return True
    st.error("You don't have permission to view this page.")
    return False


# =========================================================
# BACKUPS (automatic + manual)
# =========================================================

def make_backup(tag="auto") -> str:
    """Consistent snapshot using SQLite's online-backup API, verified, optionally
    copied to a second folder (e.g. a Google Drive / OneDrive / pen-drive folder)."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(BACKUP_DIR, f"kkg_{stamp}_{tag}.db")

    with db.lock:
        dst = sqlite3.connect(dest)
        try:
            db.conn.backup(dst)
        finally:
            dst.close()

    chk = sqlite3.connect(dest)
    ok = chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    chk.close()
    if not ok:
        os.remove(dest)
        raise RuntimeError("Backup failed its integrity check.")

    now = datetime.datetime.now().isoformat(timespec="seconds")
    extra = get_setting("backup_dir2").strip()
    if extra:
        try:
            os.makedirs(extra, exist_ok=True)
            shutil.copy2(dest, os.path.join(extra, os.path.basename(dest)))
            set_setting("last_offsite", now)
            set_setting("offsite_error", "")
            _prune(extra)
        except Exception as e:
            log.exception("Second-folder backup failed")
            set_setting("offsite_error", str(e))

    set_setting("last_backup", now)
    _prune(BACKUP_DIR)
    return dest


def _prune(folder, keep_auto=30):
    autos = sorted(glob.glob(os.path.join(folder, "kkg_*_auto.db")))
    for f in autos[:-keep_auto]:
        try:
            os.remove(f)
        except OSError:
            pass


@st.cache_resource
def _start_scheduler():
    def loop():
        while True:
            try:
                last = get_setting("last_backup")
                due = True
                if last:
                    age = datetime.datetime.now() - datetime.datetime.fromisoformat(last)
                    due = age.total_seconds() > 12 * 3600
                if due:
                    make_backup("auto")
            except Exception:
                log.exception("Scheduled backup failed")
            time.sleep(3600)

    t = threading.Thread(target=loop, daemon=True, name="kkg-backup")
    t.start()
    return t


_start_scheduler()


def backup_status():
    last = get_setting("last_backup")
    off = get_setting("last_offsite")
    age_h = None
    if last:
        age_h = (datetime.datetime.now() - datetime.datetime.fromisoformat(last)).total_seconds() / 3600
    return {"last": last, "age_h": age_h, "offsite": off,
            "offsite_dir": get_setting("backup_dir2").strip(),
            "error": get_setting("offsite_error")}


# =========================================================
# LEDGER + STOCK HELPERS
# =========================================================

OUTSTANDING_SQL = """
SELECT
  COALESCE((SELECT SUM(due) FROM transactions WHERE phone=? AND type='SALE'), 0)
- COALESCE((SELECT SUM(amount) FROM payments WHERE phone=?), 0)
"""


def outstanding_for(phone: str) -> float:
    rows = db.run(OUTSTANDING_SQL, (phone, phone), True)
    return round(float(list(rows[0].values())[0]), 2) if rows else 0.0


def sync_stock(conn, pid):
    conn.execute("UPDATE products SET stock=(SELECT COALESCE(SUM(qty),0) "
                 "FROM product_batches WHERE product_id=?) WHERE id=?", (pid, pid))


def restore_to_batch(conn, product_id, batch_id, qty, cost, label):
    """Put returned/voided quantity back into its original batch (or a new one)."""
    if batch_id:
        cur = conn.execute("UPDATE product_batches SET qty=qty+? WHERE id=?", (qty, batch_id))
        if cur.rowcount:
            sync_stock(conn, product_id)
            return
    conn.execute("INSERT INTO product_batches(product_id,batch_no,expiry,qty,cost,received,supplier) "
                 "VALUES(?,?,?,?,?,?,?)", (product_id, label, None, qty, cost, today_str(), ""))
    sync_stock(conn, product_id)


# =========================================================
# FINANCE ENGINE
# =========================================================

class FinanceEngine:

    @staticmethod
    def _gross_profit(day: str = None) -> float:
        q1 = ("SELECT COALESCE(SUM((i.price - i.cost) * i.qty),0) v FROM tx_items i "
              "JOIN transactions t ON t.id=i.tx_id WHERE t.type='SALE'")
        q2 = "SELECT COALESCE(SUM((price - cost) * qty),0) v FROM returns WHERE 1=1"
        p1 = p2 = ()
        if day:
            q1 += " AND substr(t.created,1,10)=?"
            q2 += " AND substr(created,1,10)=?"
            p1 = p2 = (day,)
        return float(db.run(q1, p1, True)[0]["v"]) - float(db.run(q2, p2, True)[0]["v"])

    @staticmethod
    def _expenses(day: str = None) -> float:
        q, p = "SELECT COALESCE(SUM(amount),0) v FROM expenses", ()
        if day:
            q += " WHERE substr(created,1,10)=?"
            p = (day,)
        return float(db.run(q, p, True)[0]["v"])

    @staticmethod
    def today_profit() -> float:
        d = today_str()
        return FinanceEngine._gross_profit(d) - FinanceEngine._expenses(d)

    @staticmethod
    def real_profit() -> float:
        return FinanceEngine._gross_profit() - FinanceEngine._expenses()

    @staticmethod
    def today_sales() -> float:
        r = db.run("SELECT COALESCE(SUM(total),0) v, COUNT(*) n FROM transactions "
                   "WHERE type='SALE' AND substr(created,1,10)=?", (today_str(),), True)[0]
        return float(r["v"]), int(r["n"])

    @staticmethod
    def total_receivables() -> float:
        r = db.run("SELECT COALESCE((SELECT SUM(due) FROM transactions WHERE type='SALE'),0)"
                   " - COALESCE((SELECT SUM(amount) FROM payments),0) AS v", fetch=True)
        return float(r[0]["v"])


# =========================================================
# SALES / RETURNS / VOIDS (all atomic)
# =========================================================

def finalize_sale(phone: str, cart: list, paid: float) -> str:
    """Validates and writes a sale in ONE transaction. Stock is taken from the
    batches that expire first (FEFO); expired batches are never sold."""
    if not cart:
        raise ValueError("Cart is empty.")

    total = round(sum(i["qty"] * i["price"] for i in cart), 2)
    paid = round(float(paid), 2)
    if paid < 0 or paid > total:
        raise ValueError("Paid amount must be between 0 and the bill total.")
    due = round(total - paid, 2)

    txid = str(uuid.uuid4())
    now = str(datetime.datetime.now())
    today = today_str()

    with db.transaction() as conn:
        lines = []
        for it in cart:
            p = conn.execute("SELECT name,hsn,gst_rate FROM products WHERE id=?",
                             (it["pid"],)).fetchone()
            if p is None:
                raise ValueError(f"Product '{it['name']}' no longer exists.")
            batches = conn.execute(
                "SELECT b.id,b.batch_no,b.qty,COALESCE(b.cost,pr.cost) "
                "FROM product_batches b JOIN products pr ON pr.id=b.product_id "
                "WHERE b.product_id=? AND b.qty>0 AND (b.expiry IS NULL OR b.expiry>=?) "
                "ORDER BY b.expiry IS NULL, b.expiry, b.id", (it["pid"], today)).fetchall()
            avail = sum(b[2] for b in batches)
            if avail < it["qty"]:
                raise ValueError(f"Not enough sellable stock for '{it['name']}' "
                                 f"(available {avail}; expired batches cannot be sold).")
            need = it["qty"]
            for bid, bno, bqty, bcost in batches:
                if need <= 0:
                    break
                take = min(need, bqty)
                conn.execute("UPDATE product_batches SET qty=qty-? WHERE id=?", (take, bid))
                lines.append((it["pid"], p[0], take, it["price"], bcost, bid, bno,
                              p[1] or "", p[2] or 0))
                need -= take
            sync_stock(conn, it["pid"])

        if due > 0:
            cust = conn.execute("SELECT credit_limit FROM customers WHERE phone=?",
                                (phone,)).fetchone()
            if cust is None:
                raise ValueError("Customer not found.")
            owed = conn.execute(OUTSTANDING_SQL, (phone, phone)).fetchone()[0]
            if owed + due > cust[0] + 1e-9:
                raise ValueError(f"Credit limit exceeded: limit {money(cust[0])}, "
                                 f"already owes {money(owed)}, this bill adds {money(due)}.")

        prefix = f"KKG/{fin_year()}/"
        n = conn.execute("SELECT COUNT(*) FROM transactions WHERE invoice_no LIKE ?",
                         (prefix + "%",)).fetchone()[0] + 1
        invoice = f"{prefix}{n:04d}"

        conn.execute("INSERT INTO transactions(id,phone,total,paid,due,type,created,invoice_no) "
                     "VALUES(?,?,?,?,?,?,?,?)", (txid, phone, total, paid, due, "SALE", now, invoice))
        for ln in lines:
            conn.execute("INSERT INTO tx_items(tx_id,product_id,product,qty,price,cost,batch_id,"
                         "batch_no,hsn,gst_rate) VALUES(?,?,?,?,?,?,?,?,?,?)", (txid,) + ln)

    audit("SALE", f"{invoice} total={total} paid={paid} due={due}")
    return txid


def process_return(item_id: int, qty: int, reason: str) -> dict:
    user = st.session_state.get("user", "system")
    with db.transaction() as conn:
        it = conn.execute(
            "SELECT i.id,i.tx_id,i.product_id,i.batch_id,i.qty,i.price,i.cost,t.phone,t.type,"
            "COALESCE(t.invoice_no,substr(t.id,1,8)) FROM tx_items i "
            "JOIN transactions t ON t.id=i.tx_id WHERE i.id=?", (item_id,)).fetchone()
        if it is None or it[8] != "SALE":
            raise ValueError("This bill is not active.")
        already = conn.execute("SELECT COALESCE(SUM(qty),0) FROM returns WHERE item_id=?",
                               (item_id,)).fetchone()[0]
        remaining = it[4] - already
        if qty < 1 or qty > remaining:
            raise ValueError(f"You can return between 1 and {remaining} of this item.")

        value = round(qty * it[5], 2)
        owed = conn.execute(OUTSTANDING_SQL, (it[7], it[7])).fetchone()[0]
        credit = round(min(value, max(owed, 0)), 2)
        cash = round(value - credit, 2)
        now = str(datetime.datetime.now())

        restore_to_batch(conn, it[2], it[3], qty, it[6], "RETURNED")
        conn.execute("INSERT INTO returns(tx_id,item_id,product_id,batch_id,qty,price,cost,"
                     "refund_credit,refund_cash,reason,user,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                     (it[1], item_id, it[2], it[3], qty, it[5], it[6], credit, cash, reason, user, now))
        if credit > 0:
            conn.execute("INSERT INTO payments(phone,amount,note,created) VALUES(?,?,?,?)",
                         (it[7], credit, f"Return credit - bill {it[9]}", now))
    audit("RETURN", f"item {item_id} qty {qty} value {value} ({reason})")
    return {"value": value, "credit": credit, "cash": cash}


def void_sale(txid: str, reason: str):
    user = st.session_state.get("user", "system")
    role = st.session_state.get("role", "staff")
    with db.transaction() as conn:
        tx = conn.execute("SELECT type,created,COALESCE(invoice_no,substr(id,1,8)) "
                          "FROM transactions WHERE id=?", (txid,)).fetchone()
        if tx is None or tx[0] != "SALE":
            raise ValueError("This bill is already voided or does not exist.")
        if conn.execute("SELECT COUNT(*) FROM returns WHERE tx_id=?", (txid,)).fetchone()[0]:
            raise ValueError("This bill already has returns. Process further returns instead of voiding.")
        if role != "admin" and tx[1][:10] != today_str():
            raise ValueError("Staff can only void today's bills. Ask an admin.")
        for pid, bid, qty, cost in conn.execute(
                "SELECT product_id,batch_id,qty,cost FROM tx_items WHERE tx_id=?", (txid,)).fetchall():
            if pid:
                restore_to_batch(conn, pid, bid, qty, cost, "VOID-RESTORE")
        conn.execute("UPDATE transactions SET type='VOID',void_reason=?,voided_by=?,voided_at=? "
                     "WHERE id=?", (reason, user, str(datetime.datetime.now()), txid))
    audit("VOID", f"{tx[2]} ({reason})")


# =========================================================
# INVOICE (printable HTML + WhatsApp text)
# =========================================================

def _bill_data(txid):
    tx = db.run("SELECT t.*, c.name AS cname FROM transactions t "
                "LEFT JOIN customers c ON c.phone=t.phone WHERE t.id=?", (txid,), True)
    if not tx:
        return None, []
    items = db.run("SELECT i.*, b.expiry FROM tx_items i "
                   "LEFT JOIN product_batches b ON b.id=i.batch_id WHERE i.tx_id=? ORDER BY i.id",
                   (txid,), True)
    return tx[0], items


def bill_number(tx):
    return tx.get("invoice_no") or tx["id"][:8]


def build_invoice_html(txid: str) -> str:
    tx, items = _bill_data(txid)
    if tx is None:
        return "<p>Bill not found.</p>"

    gstin = get_setting("gstin").strip()
    title = "TAX INVOICE" if gstin else "INVOICE"
    rows, taxable_sum, gst_sum = "", 0.0, 0.0
    for n, i in enumerate(items, 1):
        amt = i["qty"] * i["price"]
        r = i.get("gst_rate") or 0
        taxable = amt / (1 + r / 100)
        taxable_sum += taxable
        gst_sum += amt - taxable
        exp = f" / {esc(i['expiry'])}" if i.get("expiry") else ""
        rows += (f"<tr><td>{n}</td><td>{esc(i['product'])}</td><td>{esc(i.get('hsn') or '')}</td>"
                 f"<td>{esc(i.get('batch_no') or '')}{exp}</td><td class='r'>{i['qty']}</td>"
                 f"<td class='r'>{i['price']:,.2f}</td><td class='r'>{r:g}%</td>"
                 f"<td class='r'>{amt:,.2f}</td></tr>")

    balance = outstanding_for(tx["phone"])
    void = (f"<div class='void'>VOIDED - {esc(tx.get('void_reason'))}</div>"
            if tx["type"] == "VOID" else "")
    gst_block = ""
    if gst_sum > 0.005:
        gst_block = (f"<tr><td>Taxable value</td><td class='r'>{taxable_sum:,.2f}</td></tr>"
                     f"<tr><td>CGST</td><td class='r'>{gst_sum / 2:,.2f}</td></tr>"
                     f"<tr><td>SGST</td><td class='r'>{gst_sum / 2:,.2f}</td></tr>")

    return f"""<!doctype html><html><head><meta charset="utf-8"><title>{esc(bill_number(tx))}</title>
<style>
body{{font-family:'Segoe UI',Arial,sans-serif;color:#14532D;margin:0;padding:18px;background:#fff}}
.wrap{{max-width:760px;margin:auto;border:2px solid #15803D;border-radius:16px;padding:22px;position:relative}}
.top{{display:flex;justify-content:space-between;gap:16px;border-bottom:2px solid #BBF7D0;padding-bottom:12px}}
h1{{margin:0;font-size:22px;color:#15803D}} .muted{{color:#475569;font-size:12.5px;line-height:1.5}}
.tag{{background:#15803D;color:#fff;padding:4px 12px;border-radius:999px;font-weight:700;font-size:13px;display:inline-block}}
table{{width:100%;border-collapse:collapse;margin-top:14px;font-size:13px}}
th{{background:#DCFCE7;text-align:left;padding:7px;border-bottom:2px solid #15803D}}
td{{padding:7px;border-bottom:1px solid #E2E8F0}} .r{{text-align:right}}
.tot{{width:50%;margin-left:auto}} .tot td{{border:none;padding:4px 7px}}
.grand td{{font-weight:700;font-size:15px;border-top:2px solid #15803D}}
.due td{{color:#B91C1C;font-weight:700}}
.foot{{margin-top:16px;text-align:center;font-size:12.5px;color:#475569}}
.void{{position:absolute;top:40%;left:12%;transform:rotate(-15deg);font-size:34px;font-weight:800;
color:rgba(185,28,28,.35);border:4px solid rgba(185,28,28,.35);padding:6px 16px;border-radius:12px}}
.btn{{display:block;margin:14px auto 0;padding:10px 22px;border:0;border-radius:12px;background:#15803D;
color:#fff;font-weight:700;cursor:pointer;font-size:14px}}
@media print{{.btn{{display:none}} body{{padding:0}} .wrap{{border:1px solid #999}}}}
</style></head><body><div class="wrap">{void}
<div class="top"><div><h1>{esc(get_setting('shop_name'))}</h1>
<div class="muted">{esc(get_setting('address'))}<br>Phone: {esc(get_setting('phone'))}
{('<br>GSTIN: ' + esc(gstin)) if gstin else ''}{('<br>Licence: ' + esc(get_setting('licence'))) if get_setting('licence') else ''}</div></div>
<div style="text-align:right"><span class="tag">{title}</span>
<div class="muted" style="margin-top:8px">No: <b>{esc(bill_number(tx))}</b><br>Date: {esc(tx['created'][:16])}</div></div></div>
<div class="muted" style="margin-top:10px">Billed to: <b>{esc(tx.get('cname') or tx['phone'])}</b> &nbsp; ({esc(tx['phone'])})</div>
<table><tr><th>#</th><th>Item</th><th>HSN</th><th>Batch / Exp</th><th class="r">Qty</th><th class="r">Rate</th><th class="r">GST</th><th class="r">Amount</th></tr>{rows}</table>
<table class="tot">{gst_block}<tr class="grand"><td>Total (incl. GST)</td><td class="r">{money(tx['total'])}</td></tr>
<tr><td>Paid</td><td class="r">{money(tx['paid'])}</td></tr>
<tr class="due"><td>Balance on this bill</td><td class="r">{money(tx['due'])}</td></tr>
<tr><td>Your total outstanding</td><td class="r">{money(balance)}</td></tr></table>
<div class="foot">{esc(get_setting('footer'))}</div></div>
<button class="btn" onclick="window.print()">Print / Save as PDF</button></body></html>"""


def whatsapp_link(txid: str) -> str:
    tx, items = _bill_data(txid)
    if tx is None:
        return ""
    lines = [f"*{get_setting('shop_name')}*", f"Bill {bill_number(tx)}  |  {tx['created'][:10]}", ""]
    for i in items:
        lines.append(f"{i['product']} x{i['qty']} = {money(i['qty'] * i['price'])}")
    lines += ["", f"Total: {money(tx['total'])}", f"Paid: {money(tx['paid'])}",
              f"Balance on this bill: {money(tx['due'])}",
              f"Total outstanding: {money(outstanding_for(tx['phone']))}", "", get_setting("footer")]
    phone = "".join(ch for ch in tx["phone"] if ch.isdigit())
    if len(phone) == 10:
        phone = "91" + phone
    return f"https://wa.me/{phone}?text={urllib.parse.quote(chr(10).join(lines))}"


def render_html(doc: str, height: int):
    """Show an HTML document inline (st.iframe on new Streamlit, components.html on older)."""
    if hasattr(st, "iframe"):
        st.iframe(doc, height=height)
    else:
        components.html(doc, height=height, scrolling=True)


def bill_panel(txid: str, key: str):
    """Download / print / WhatsApp controls for one bill."""
    tx, _ = _bill_data(txid)
    if tx is None:
        return
    inv_html = build_invoice_html(txid)
    c1, c2 = st.columns(2)
    c1.download_button("Download bill (open to print / save PDF)", inv_html.encode("utf-8"),
                       file_name=f"bill_{bill_number(tx).replace('/', '-')}.html",
                       mime="text/html", key=f"dl_{key}")
    c2.markdown(f'<a class="wa-btn" href="{esc(whatsapp_link(txid))}" target="_blank" rel="noopener">'
                f'{svg("send", 18)} Send on WhatsApp</a>', unsafe_allow_html=True)
    with st.expander("Preview bill"):
        render_html(inv_html, 620)


# =========================================================
# REPORTS + EXCEL EXPORT
# =========================================================

def load_items_df(start, end) -> pd.DataFrame:
    cols = ["invoice", "date", "customer", "phone", "product", "hsn", "batch", "qty", "rate",
            "gst_rate", "amount", "cost", "profit"]
    df = qdf("""SELECT COALESCE(t.invoice_no,substr(t.id,1,8)) invoice, substr(t.created,1,10) date,
                COALESCE(c.name,'') customer, t.phone, i.product, COALESCE(i.hsn,'') hsn,
                COALESCE(i.batch_no,'') batch, i.qty, i.price rate, COALESCE(i.gst_rate,0) gst_rate,
                i.qty*i.price amount, i.cost, (i.price-i.cost)*i.qty profit
                FROM tx_items i JOIN transactions t ON t.id=i.tx_id
                LEFT JOIN customers c ON c.phone=t.phone
                WHERE t.type='SALE' AND substr(t.created,1,10) BETWEEN ? AND ?
                ORDER BY t.created""", (str(start), str(end)), cols)
    df["taxable"] = (df["amount"] / (1 + df["gst_rate"] / 100)).round(2)
    df["cgst"] = ((df["amount"] - df["taxable"]) / 2).round(2)
    df["sgst"] = df["cgst"]
    return df


def load_returns_df(start, end) -> pd.DataFrame:
    cols = ["date", "invoice", "product", "qty", "rate", "amount", "gst_rate",
            "credited_to_account", "cash_refunded", "reason", "user"]
    return qdf("""SELECT substr(r.created,1,10) date, COALESCE(t.invoice_no,substr(t.id,1,8)) invoice,
                i.product, r.qty, r.price rate, r.qty*r.price amount, COALESCE(i.gst_rate,0) gst_rate,
                r.refund_credit credited_to_account, r.refund_cash cash_refunded, r.reason, r.user
                FROM returns r JOIN tx_items i ON i.id=r.item_id JOIN transactions t ON t.id=r.tx_id
                WHERE substr(r.created,1,10) BETWEEN ? AND ? ORDER BY r.created""",
               (str(start), str(end)), cols)


def gst_summary(items: pd.DataFrame, rets: pd.DataFrame) -> pd.DataFrame:
    s = items.groupby("gst_rate").agg(sales_value=("amount", "sum"), taxable=("taxable", "sum"),
                                     cgst=("cgst", "sum"), sgst=("sgst", "sum"))
    if not rets.empty:
        r = rets.copy()
        r["taxable"] = r["amount"] / (1 + r["gst_rate"] / 100)
        r["gst"] = r["amount"] - r["taxable"]
        g = r.groupby("gst_rate").agg(ret_value=("amount", "sum"), ret_taxable=("taxable", "sum"),
                                      ret_gst=("gst", "sum"))
        s = s.join(g, how="outer").fillna(0)
        s["sales_value"] -= s["ret_value"]
        s["taxable"] -= s["ret_taxable"]
        s["cgst"] -= s["ret_gst"] / 2
        s["sgst"] -= s["ret_gst"] / 2
        s = s[["sales_value", "taxable", "cgst", "sgst"]]
    s = s.round(2).reset_index().rename(columns={"gst_rate": "GST %", "sales_value": "net_sales_incl_gst"})
    return s


def build_excel(start, end) -> bytes:
    items = load_items_df(start, end)
    rets = load_returns_df(start, end)
    bills = qdf("""SELECT COALESCE(t.invoice_no,substr(t.id,1,8)) invoice, substr(t.created,1,16) date,
                COALESCE(c.name,'') customer, t.phone, t.total, t.paid, t.due, t.type status,
                COALESCE(t.void_reason,'') void_reason
                FROM transactions t LEFT JOIN customers c ON c.phone=t.phone
                WHERE substr(t.created,1,10) BETWEEN ? AND ? ORDER BY t.created""",
                (str(start), str(end)))
    pays = qdf("""SELECT substr(p.created,1,16) date, COALESCE(c.name,'') customer, p.phone, p.amount, p.note
                FROM payments p LEFT JOIN customers c ON c.phone=p.phone
                WHERE substr(p.created,1,10) BETWEEN ? AND ? ORDER BY p.created""",
                (str(start), str(end)))
    exps = qdf("SELECT substr(created,1,16) date, category, amount FROM expenses "
               "WHERE substr(created,1,10) BETWEEN ? AND ? ORDER BY created", (str(start), str(end)))
    stock = qdf("""SELECT p.name, p.hsn, p.gst_rate, p.price, p.cost, p.min_stock, p.stock total_on_hand
                FROM products p ORDER BY p.name""")
    batches = qdf("""SELECT p.name product, b.batch_no, b.expiry, b.qty, b.cost, b.received, b.supplier
                FROM product_batches b JOIN products p ON p.id=b.product_id
                WHERE b.qty>0 ORDER BY p.name, b.expiry""")
    custs = qdf("""SELECT c.name, c.phone, c.credit_limit,
                COALESCE((SELECT SUM(due) FROM transactions t WHERE t.phone=c.phone AND t.type='SALE'),0)
                - COALESCE((SELECT SUM(amount) FROM payments p WHERE p.phone=c.phone),0) outstanding
                FROM customers c ORDER BY c.name""")

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        sheets = {"GST Summary": gst_summary(items, rets) if not items.empty else pd.DataFrame(),
                  "Bills": bills, "Items": items, "Returns": rets, "Payments": pays,
                  "Expenses": exps, "Stock": stock, "Batches": batches, "Customers": custs}
        for name, df in sheets.items():
            df.to_excel(w, sheet_name=name, index=False)
            ws = w.sheets[name]
            for idx, col in enumerate(df.columns, 1):
                width = max([len(str(col))] + [len(str(v)) for v in df[col].head(300)]) + 2
                ws.column_dimensions[ws.cell(row=1, column=idx).column_letter].width = min(width, 42)
    return buf.getvalue()


# =========================================================
# UI KIT  (design system: Organic Biophilic — earth green + harvest gold)
# =========================================================

ICONS = {
    "leaf": '<path d="M11 20A7 7 0 0 1 9.8 6.1C15.5 5 17 4.48 19 2c1 2 2 4.18 2 8 0 5.5-4.78 10-10 10Z"/><path d="M2 21c0-3 1.85-5.36 5.08-6C9.5 14.52 12 13 13 12"/>',
    "dashboard": '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
    "cart": '<circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/><path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57l1.65-7.43H5.12"/>',
    "box": '<path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/>',
    "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    "rupee": '<path d="M6 3h12"/><path d="M6 8h12"/><path d="m6 13 8.5 8"/><path d="M6 13h3"/><path d="M9 13c6.667 0 6.667-10 0-10"/>',
    "receipt": '<path d="M4 2v20l2-1 2 1 2-1 2 1 2-1 2 1 2-1 2 1V2l-2 1-2-1-2 1-2-1-2 1-2-1-2 1Z"/><path d="M16 8h-6a2 2 0 1 0 0 4h4a2 2 0 1 1 0 4H8"/><path d="M12 17.5v-11"/>',
    "trend": '<polyline points="22 7 13.5 15.5 8.5 10.5 2 17"/><polyline points="16 7 22 7 22 13"/>',
    "alert": '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
    "shield": '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m9 12 2 2 4-4"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M2 12h3M19 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    "download": '<path d="M12 15V3"/><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/>',
    "lock": '<rect width="18" height="11" x="3" y="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    "clipboard": '<rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/>',
    "wallet": '<path d="M19 7V4a1 1 0 0 0-1-1H5a2 2 0 0 0 0 4h15a1 1 0 0 1 1 1v4h-3a2 2 0 0 0 0 4h3a1 1 0 0 0 1-1v-2a1 1 0 0 0-1-1"/><path d="M3 5v14a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-4"/>',
    "send": '<path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/>',
    "key": '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>',
}


def svg(name, size=24):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 24 24" '
            f'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            f'stroke-linejoin="round" aria-hidden="true">{ICONS.get(name, ICONS["leaf"])}</svg>')


def _h(s: str) -> str:
    """Collapse indentation so Markdown never treats HTML as a code block."""
    return "".join(line.strip() for line in s.splitlines())


CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Fira+Code:wght@500;600;700&family=Fira+Sans:wght@400;500;600;700&display=swap');
:root{
  --primary:#15803D; --primary-d:#14532D; --secondary:#22C55E; --gold:#F59E0B; --gold-d:#B45309;
  --bg:#F0FDF4; --card:#FFFFFF; --border:#BBF7D0; --muted:#475569; --danger:#DC2626;
  --radius:20px; --shadow:0 10px 30px -12px rgba(20,83,45,.35);
}
html, body, .stApp, [class*="css"]{font-family:'Fira Sans','Segoe UI',system-ui,sans-serif;}
.stApp{
  background:
   radial-gradient(1100px 520px at 88% -8%, rgba(34,197,94,.26), transparent 60%),
   radial-gradient(900px 480px at -8% 18%, rgba(245,158,11,.20), transparent 58%),
   radial-gradient(800px 600px at 60% 110%, rgba(21,128,61,.14), transparent 60%), var(--bg);
}
.block-container{padding-top:1.4rem; max-width:1280px;}
header[data-testid="stHeader"]{background:transparent;}
h1,h2,h3,h4{font-family:'Fira Sans',sans-serif; color:var(--primary-d); letter-spacing:-.01em;}

/* ---------- sidebar ---------- */
[data-testid="stSidebar"]{
  background:
   url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='220' height='220' viewBox='0 0 220 220'><g fill='none' stroke='%2322C55E' stroke-opacity='.10' stroke-width='2'><path d='M30 190c0-40 20-70 60-80 0 40-20 75-60 80z'/><path d='M130 90c0-30 15-52 45-60 0 30-15 56-45 60z'/><path d='M120 200c0-25 12-42 34-48 0 25-12 44-34 48z'/></g></svg>"),
   linear-gradient(180deg,#052E16 0%,#14532D 55%,#166534 100%);
  border-right:1px solid rgba(255,255,255,.08);
}
[data-testid="stSidebar"] *{color:#ECFDF5;}
.kkg-brand{display:flex;gap:12px;align-items:center;padding:6px 4px 14px;}
.kkg-brand .logo{width:46px;height:46px;border-radius:15px;display:grid;place-items:center;
  background:linear-gradient(135deg,#FBBF24,#F59E0B);box-shadow:0 8px 20px -6px rgba(245,158,11,.7);}
.kkg-brand .logo svg{color:#1C1917;}
.kkg-brand b{font-size:16px;line-height:1.1;display:block;}
.kkg-brand span{font-size:12px;opacity:.85;}
.kkg-user{margin:4px 0 14px;padding:10px 12px;border-radius:14px;background:rgba(255,255,255,.08);
  border:1px solid rgba(255,255,255,.12);font-size:13px;}
[data-testid="stSidebar"] [role="radiogroup"]{gap:4px;}
[data-testid="stSidebar"] [data-baseweb="radio"]{
  padding:10px 14px;border-radius:14px;width:100%;cursor:pointer;transition:background .2s ease, transform .2s ease;}
[data-testid="stSidebar"] [data-baseweb="radio"] > div:first-child{display:none;}
[data-testid="stSidebar"] [data-baseweb="radio"]:hover{background:rgba(255,255,255,.12);transform:translateX(3px);}
[data-testid="stSidebar"] [data-baseweb="radio"]:has(input:checked){
  background:linear-gradient(135deg,#FBBF24,#F59E0B);box-shadow:0 8px 18px -8px rgba(245,158,11,.8);}
[data-testid="stSidebar"] [data-baseweb="radio"]:has(input:checked),
[data-testid="stSidebar"] [data-baseweb="radio"]:has(input:checked) *{color:#1C1917 !important;font-weight:700;}
[data-testid="stSidebar"] .stButton > button{
  background:rgba(255,255,255,.12);color:#fff;border:1px solid rgba(255,255,255,.28);}
[data-testid="stSidebar"] .stButton > button:hover{background:rgba(255,255,255,.22);}

/* ---------- hero ---------- */
.stApp .kkg-hero{
  position:relative;overflow:hidden;display:flex;align-items:center;gap:18px;flex-wrap:wrap;
  padding:22px 26px;margin-bottom:22px;border-radius:26px;color:#fff;box-shadow:var(--shadow);
  background:linear-gradient(120deg,#14532D 0%,#15803D 48%,#16A34A 100%);background-size:200% 200%;
  animation:kkgflow 16s ease infinite;
}
.kkg-hero::before,.kkg-hero::after{content:"";position:absolute;border-radius:50%;pointer-events:none;}
.kkg-hero::before{width:260px;height:260px;right:-60px;top:-110px;background:radial-gradient(circle,rgba(251,191,36,.55),transparent 65%);}
.kkg-hero::after{width:220px;height:220px;right:160px;bottom:-130px;background:radial-gradient(circle,rgba(255,255,255,.22),transparent 65%);}
.kkg-hero-ic{width:56px;height:56px;border-radius:18px;display:grid;place-items:center;flex:none;
  background:rgba(255,255,255,.16);border:1px solid rgba(255,255,255,.32);backdrop-filter:blur(6px);}
.kkg-hero-ic svg{color:#fff;}
.stApp .kkg-hero h1{color:#fff !important;margin:0;padding:0;font-size:28px;font-weight:700;}
.kkg-hero p{margin:2px 0 0;color:#DCFCE7;font-size:14px;}
.kkg-chip{margin-left:auto;position:relative;z-index:1;padding:8px 14px;border-radius:999px;font-weight:600;font-size:13px;
  background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.35);}
@keyframes kkgflow{0%{background-position:0% 50%}50%{background-position:100% 50%}100%{background-position:0% 50%}}

/* ---------- KPI cards ---------- */
.kkg-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:16px;margin:4px 0 22px;}
.kkg-kpi{position:relative;overflow:hidden;background:rgba(255,255,255,.88);backdrop-filter:blur(10px);
  border:1px solid var(--border);border-radius:var(--radius);padding:18px 18px 16px;box-shadow:var(--shadow);
  transition:transform .22s ease, box-shadow .22s ease;}
.kkg-kpi:hover{transform:translateY(-4px);box-shadow:0 18px 38px -14px rgba(20,83,45,.45);}
.kkg-kpi::after{content:"";position:absolute;right:-28px;top:-28px;width:96px;height:96px;border-radius:50%;opacity:.16;background:var(--tone);}
.kkg-kpi{--tone:#15803D;} .kkg-kpi.gold{--tone:#F59E0B;} .kkg-kpi.rose{--tone:#DC2626;} .kkg-kpi.teal{--tone:#0F766E;}
.kkg-kpi-ic{width:42px;height:42px;border-radius:14px;display:grid;place-items:center;margin-bottom:10px;
  background:linear-gradient(135deg,var(--tone),color-mix(in srgb,var(--tone) 60%,#000));color:#fff;}
.kkg-kpi.gold .kkg-kpi-ic{color:#1C1917;background:linear-gradient(135deg,#FBBF24,#F59E0B);}
.kkg-kpi-l{font-size:12px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);}
.kkg-kpi-v{font-family:'Fira Code',monospace;font-size:26px;font-weight:700;color:var(--primary-d);margin-top:2px;}
.kkg-kpi-s{font-size:12.5px;color:var(--muted);margin-top:2px;}

/* ---------- surfaces ---------- */
.kkg-sec{display:flex;align-items:center;gap:10px;margin:22px 0 8px;font-size:19px;font-weight:700;color:var(--primary-d);}
.kkg-sec svg{color:var(--primary);}
[data-testid="stForm"]{background:rgba(255,255,255,.92);border:1px solid var(--border);border-radius:var(--radius);
  padding:20px;box-shadow:var(--shadow);}
[data-testid="stDataFrame"]{border-radius:16px;overflow:hidden;border:1px solid var(--border);box-shadow:0 6px 20px -12px rgba(20,83,45,.4);}
[data-testid="stExpander"]{border:1px solid var(--border);border-radius:16px;background:rgba(255,255,255,.8);}
[data-testid="stAlert"]{border-radius:16px;}
.stTabs [data-baseweb="tab-list"]{gap:6px;background:rgba(255,255,255,.7);padding:6px;border-radius:16px;border:1px solid var(--border);}
.stTabs [data-baseweb="tab"]{border-radius:12px;padding:8px 16px;height:auto;font-weight:600;transition:background .2s ease;}
.stTabs [aria-selected="true"]{background:linear-gradient(135deg,#15803D,#166534);}
.stTabs [aria-selected="true"], .stTabs [aria-selected="true"] *{color:#fff !important;}
.stTabs [data-baseweb="tab-highlight"], .stTabs [data-baseweb="tab-border"]{display:none;}

/* ---------- controls ---------- */
.stButton > button, .stDownloadButton > button, [data-testid="stFormSubmitButton"] > button{
  min-height:46px;border-radius:14px;font-weight:600;border:1px solid var(--border);cursor:pointer;
  transition:transform .18s ease, box-shadow .18s ease, background .18s ease;}
.stButton > button:hover, .stDownloadButton > button:hover, [data-testid="stFormSubmitButton"] > button:hover{
  transform:translateY(-2px);box-shadow:0 10px 22px -10px rgba(20,83,45,.55);border-color:var(--primary);}
.stButton > button[kind="primary"], [data-testid="stFormSubmitButton"] > button[kind="primaryFormSubmit"],
.stButton > button[data-testid="stBaseButton-primary"]{
  background:linear-gradient(135deg,#15803D,#166534);color:#fff;border:0;}
[data-testid="stFormSubmitButton"] > button{background:linear-gradient(135deg,#15803D,#166534);color:#fff;border:0;}
[data-testid="stFormSubmitButton"] > button *{color:#fff !important;}
div[data-baseweb="input"], div[data-baseweb="select"] > div, div[data-baseweb="textarea"]{border-radius:14px !important;}
button:focus-visible, input:focus-visible, [role="radio"]:focus-visible, a:focus-visible{
  outline:3px solid var(--gold) !important;outline-offset:2px;}
.wa-btn{display:flex;align-items:center;justify-content:center;gap:8px;min-height:46px;border-radius:14px;
  background:linear-gradient(135deg,#166534,#15803D);color:#fff !important;font-weight:700;text-decoration:none !important;
  transition:transform .18s ease, box-shadow .18s ease;}
.wa-btn:hover{transform:translateY(-2px);box-shadow:0 10px 22px -10px rgba(20,83,45,.6);}
.kkg-note{padding:12px 16px;border-radius:14px;border:1px solid #FDE68A;background:#FFFBEB;color:#78350F;font-size:14px;}
.kkg-login{max-width:520px;margin:6vh auto 0;}

@media (prefers-reduced-motion: reduce){
  *{animation:none !important;transition:none !important;}
}
@media (max-width:640px){
  .stApp .kkg-hero h1{font-size:22px;} .kkg-chip{margin-left:0;}
}
</style>
"""


def inject_css():
    st.markdown(CSS, unsafe_allow_html=True)


def page_header(title, subtitle, icon="leaf"):
    st.markdown(_h(f"""<div class="kkg-hero"><div class="kkg-hero-ic">{svg(icon, 30)}</div>
        <div><h1>{esc(title)}</h1><p>{esc(subtitle)}</p></div>
        <div class="kkg-chip">{datetime.date.today().strftime('%a, %d %b %Y')}</div></div>"""),
                unsafe_allow_html=True)


def section(title, icon="leaf"):
    st.markdown(f'<div class="kkg-sec">{svg(icon, 20)}<span>{esc(title)}</span></div>',
                unsafe_allow_html=True)


def kpi_row(cards):
    """cards: (label, value, icon, tone, sub)"""
    out = "".join(
        f'<div class="kkg-kpi {tone}"><div class="kkg-kpi-ic">{svg(icon, 22)}</div>'
        f'<div class="kkg-kpi-l">{esc(label)}</div><div class="kkg-kpi-v">{esc(value)}</div>'
        f'<div class="kkg-kpi-s">{esc(sub)}</div></div>'
        for label, value, icon, tone, sub in cards)
    st.markdown(f'<div class="kkg-kpis">{out}</div>', unsafe_allow_html=True)


def show_df(df, **kw):
    try:
        st.dataframe(df, hide_index=True, width="stretch", **kw)
    except Exception:
        st.dataframe(df, hide_index=True, use_container_width=True, **kw)


def full_width_button(label, **kw):
    try:
        return st.button(label, width="stretch", **kw)
    except Exception:
        return st.button(label, use_container_width=True, **kw)


# =========================================================
# AUTH
# =========================================================

def first_run_setup_ui():
    page_header("First-time setup", "Create the administrator account to begin", "key")
    st.markdown('<div class="kkg-login">', unsafe_allow_html=True)
    with st.form("setup_admin"):
        u = st.text_input("Admin username")
        p1 = st.text_input("Password (min 8 characters)", type="password")
        p2 = st.text_input("Confirm password", type="password")
        if st.form_submit_button("Create admin"):
            if not u.strip():
                st.error("Username is required.")
            elif len(p1) < 8:
                st.error("Password must be at least 8 characters.")
            elif p1 != p2:
                st.error("Passwords do not match.")
            elif db.run("INSERT INTO users VALUES(?,?,?)", (u.strip(), hash_pass(p1), "admin")):
                audit("CREATE_ADMIN", u.strip())
                st.success("Admin created. Please log in.")
                st.rerun()
            else:
                st.error("Could not create the admin user.")
    st.markdown("</div>", unsafe_allow_html=True)


def login_ui():
    if db.run("SELECT COUNT(*) n FROM users", fetch=True)[0]["n"] == 0:
        first_run_setup_ui()
        return

    page_header(META["brand"], f"{META['location']}  -  Enterprise sign in", "lock")
    st.markdown('<div class="kkg-login">', unsafe_allow_html=True)
    with st.form("login"):
        u = st.text_input("Username")
        p = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in")
    st.markdown("</div>", unsafe_allow_html=True)

    if submitted:
        res = db.run("SELECT * FROM users WHERE username=?", (u.strip(),), True)
        if res and verify_pass(p, res[0]["password"]):
            if not res[0]["password"].startswith("pbkdf2$"):
                db.run("UPDATE users SET password=? WHERE username=?",
                       (hash_pass(p), res[0]["username"]))
            st.session_state.user = res[0]["username"]
            st.session_state.role = res[0]["role"]
            audit("LOGIN", res[0]["username"])
            st.rerun()
        else:
            st.error("Invalid username or password.")


def logout():
    audit("LOGOUT", st.session_state.get("user"))
    for k in ("user", "role", "cart", "flash", "last_sale"):
        st.session_state.pop(k, None)
    st.rerun()


# =========================================================
# DASHBOARD
# =========================================================

def dashboard():
    if not require_role("admin"):
        return
    page_header("Business command center", "Sales, profit, credit and stock health at a glance", "dashboard")

    sales, bills = FinanceEngine.today_sales()
    kpi_row([
        ("Today's sales", money(sales), "receipt", "", f"{bills} bill(s) today"),
        ("Today net profit", money(FinanceEngine.today_profit()), "trend", "gold", "After cost, returns, expenses"),
        ("All-time net profit", money(FinanceEngine.real_profit()), "wallet", "teal", "Since you started"),
        ("Owed by customers", money(FinanceEngine.total_receivables()), "rupee", "rose", "Credit to collect"),
    ])

    bs = backup_status()
    if bs["age_h"] is None or bs["age_h"] > 24:
        st.error("No recent backup. Open the Backup page and run one now.")
    elif not bs["offsite_dir"]:
        st.markdown('<div class="kkg-note"><b>One step left for safe backups:</b> backups are saved on this '
                    'laptop only. Set a second folder (Google Drive / OneDrive / pen drive) on the Backup page '
                    'so a laptop failure cannot erase your ledger.</div>', unsafe_allow_html=True)

    section("Sales - last 7 days", "trend")
    days = [(datetime.date.today() - datetime.timedelta(days=i)) for i in range(6, -1, -1)]
    rows = db.run("SELECT substr(created,1,10) d, SUM(total) v FROM transactions WHERE type='SALE' "
                  "AND substr(created,1,10)>=? GROUP BY d", (str(days[0]),), True)
    m = {r["d"]: r["v"] for r in rows}
    chart = pd.DataFrame({"Sales": [m.get(str(d), 0) for d in days]},
                         index=[d.strftime("%d %b") for d in days])
    try:
        st.bar_chart(chart, color="#15803D")
    except TypeError:
        st.bar_chart(chart)

    c1, c2 = st.columns(2)
    with c1:
        section("Low stock", "alert")
        low = qdf(f"""SELECT p.name, COALESCE((SELECT SUM(qty) FROM product_batches b WHERE b.product_id=p.id
                      AND b.qty>0 AND (b.expiry IS NULL OR b.expiry>=?)),0) AS sellable, p.min_stock
                      FROM products p ORDER BY sellable""", (today_str(),))
        low = low[low["sellable"] <= low["min_stock"]] if not low.empty else low
        show_df(low) if not low.empty else st.success("All products are above minimum level.")
    with c2:
        section("Expired / expiring soon", "clock")
        limit = str(datetime.date.today() + datetime.timedelta(days=EXPIRY_WARN_DAYS))
        exp = qdf("""SELECT p.name product, b.batch_no, b.expiry, b.qty FROM product_batches b
                     JOIN products p ON p.id=b.product_id WHERE b.qty>0 AND b.expiry IS NOT NULL
                     AND b.expiry<=? ORDER BY b.expiry""", (limit,))
        if exp.empty:
            st.success(f"Nothing expires in the next {EXPIRY_WARN_DAYS} days.")
        else:
            exp["status"] = exp["expiry"].apply(lambda e: "EXPIRED" if e < today_str() else "Expiring")
            show_df(exp)


# =========================================================
# INVENTORY (products, batches, expiry, GST)
# =========================================================

def inventory_ui():
    page_header("Inventory", "Products, batches, expiry dates and GST details", "box")
    is_admin = st.session_state.get("role") == "admin"
    tabs = st.tabs(["Stock", "Batches & expiry"] + (["Receive stock", "Add / edit product"] if is_admin else []))

    prods = db.run("SELECT * FROM products ORDER BY name", fetch=True)

    with tabs[0]:
        df = qdf("""SELECT p.name, p.unit, p.hsn, p.gst_rate AS "GST %", p.price AS "price (incl GST)", p.cost,
                    COALESCE((SELECT SUM(qty) FROM product_batches b WHERE b.product_id=p.id AND b.qty>0
                    AND (b.expiry IS NULL OR b.expiry>=?)),0) AS sellable, p.stock AS on_hand, p.min_stock
                    FROM products p ORDER BY p.name""", (today_str(),))
        show_df(df) if not df.empty else st.info("No products yet.")

    with tabs[1]:
        bdf = qdf("""SELECT b.id, p.name product, b.batch_no, b.expiry, b.qty, b.cost, b.supplier, b.received
                     FROM product_batches b JOIN products p ON p.id=b.product_id WHERE b.qty>0
                     ORDER BY b.expiry IS NULL, b.expiry""")
        if bdf.empty:
            st.info("No batches in stock.")
        else:
            limit = str(datetime.date.today() + datetime.timedelta(days=EXPIRY_WARN_DAYS))

            def status(e):
                if not isinstance(e, str) or not e:
                    return "No expiry"
                return "EXPIRED" if e < today_str() else ("Expiring soon" if e <= limit else "OK")
            bdf["status"] = bdf["expiry"].apply(status)
            show_df(bdf.drop(columns=["id"]))

            if is_admin:
                with st.expander("Adjust or write off a batch"):
                    labels = {f"{r.product} - batch {r.batch_no} (qty {r.qty}, exp {r.expiry or 'n/a'})": r
                              for r in bdf.itertuples()}
                    sel = labels[st.selectbox("Batch", list(labels.keys()))]
                    with st.form("adj_batch"):
                        newq = st.number_input("Correct quantity", min_value=0, step=1, value=int(sel.qty))
                        why = st.text_input("Reason (required)", placeholder="expired / damaged / count correction")
                        if st.form_submit_button("Apply"):
                            if not why.strip():
                                st.error("Please enter a reason.")
                            else:
                                with db.transaction() as conn:
                                    pid = conn.execute("SELECT product_id FROM product_batches WHERE id=?",
                                                       (int(sel.id),)).fetchone()[0]
                                    conn.execute("UPDATE product_batches SET qty=? WHERE id=?", (int(newq), int(sel.id)))
                                    sync_stock(conn, pid)
                                audit("BATCH_ADJUST", f"{sel.product}/{sel.batch_no}: {sel.qty}->{int(newq)} ({why})")
                                st.success("Batch updated.")
                                st.rerun()

    if not is_admin:
        return

    with tabs[2]:
        if not prods:
            st.info("Add a product first.")
        else:
            labels = {p["name"]: p for p in prods}
            with st.form("recv", clear_on_submit=True):
                pn = st.selectbox("Product", list(labels.keys()))
                batch = st.text_input("Batch number (from the pack / invoice)")
                has_exp = st.checkbox("This batch has an expiry date", value=True)
                exp = st.date_input("Expiry date", value=datetime.date.today() + datetime.timedelta(days=365))
                qty = st.number_input("Quantity received", min_value=1, step=1, value=1)
                cost = st.number_input("Purchase cost per unit", min_value=0.0, step=1.0,
                                       value=float(labels[pn]["cost"]))
                supplier = st.text_input("Supplier (optional)")
                if st.form_submit_button("Receive stock"):
                    if not batch.strip():
                        st.error("Batch number is required.")
                    else:
                        p = labels[pn]
                        e = str(exp) if has_exp else None
                        with db.transaction() as conn:
                            row = conn.execute("SELECT id FROM product_batches WHERE product_id=? AND batch_no=?",
                                               (p["id"], batch.strip())).fetchone()
                            if row:
                                conn.execute("UPDATE product_batches SET qty=qty+?,cost=?,expiry=COALESCE(?,expiry) WHERE id=?",
                                             (int(qty), cost, e, row[0]))
                            else:
                                conn.execute("INSERT INTO product_batches(product_id,batch_no,expiry,qty,cost,received,supplier) "
                                             "VALUES(?,?,?,?,?,?,?)", (p["id"], batch.strip(), e, int(qty), cost, today_str(), supplier))
                            conn.execute("UPDATE products SET cost=? WHERE id=?", (cost, p["id"]))
                            sync_stock(conn, p["id"])
                        audit("RECEIVE_STOCK", f"{pn} batch {batch.strip()} +{int(qty)}")
                        st.success(f"Received {int(qty)} x {pn}.")

    with tabs[3]:
        section("Add a product", "box")
        with st.form("add_prod", clear_on_submit=True):
            c1, c2 = st.columns(2)
            n = c1.text_input("Name")
            unit = c2.text_input("Unit", value="pcs", help="bag, kg, litre, packet ...")
            hsn = c1.text_input("HSN code")
            gst = c2.selectbox("GST rate %", GST_RATES, format_func=lambda x: f"{x:g}%")
            price = c1.number_input("Selling price (GST-inclusive)", min_value=0.0, step=1.0)
            cost = c2.number_input("Cost price", min_value=0.0, step=1.0)
            mn = c1.number_input("Minimum stock alert", min_value=0, step=1, value=5)
            if st.form_submit_button("Add product"):
                if not n.strip():
                    st.error("Name is required.")
                elif price < cost:
                    st.error("Selling price is below cost - check the values.")
                elif db.run("INSERT INTO products(name,price,cost,stock,min_stock,hsn,gst_rate,unit) "
                            "VALUES(?,?,?,?,?,?,?,?)", (n.strip(), price, cost, 0, int(mn), hsn.strip(), gst, unit.strip() or "pcs")):
                    audit("ADD_PRODUCT", n.strip())
                    st.success("Product added. Use 'Receive stock' to add batches.")
                else:
                    st.error("Could not add (a product with this name may already exist).")

        if prods:
            section("Edit a product", "settings")
            labels = {p["name"]: p for p in prods}
            sel = labels[st.selectbox("Product to edit", list(labels.keys()), key="edit_sel")]
            with st.form("edit_prod"):
                c1, c2 = st.columns(2)
                name = c1.text_input("Name", value=sel["name"])
                unit = c2.text_input("Unit", value=sel.get("unit") or "pcs")
                hsn = c1.text_input("HSN code", value=sel.get("hsn") or "")
                cur = float(sel.get("gst_rate") or 0)
                gst = c2.selectbox("GST rate %", GST_RATES, index=GST_RATES.index(cur) if cur in GST_RATES else 0,
                                   format_func=lambda x: f"{x:g}%")
                price = c1.number_input("Selling price (GST-inclusive)", min_value=0.0, step=1.0, value=float(sel["price"]))
                cost = c2.number_input("Cost price", min_value=0.0, step=1.0, value=float(sel["cost"]))
                mn = c1.number_input("Minimum stock alert", min_value=0, step=1, value=int(sel["min_stock"]))
                if st.form_submit_button("Save changes"):
                    if db.run("UPDATE products SET name=?,unit=?,hsn=?,gst_rate=?,price=?,cost=?,min_stock=? WHERE id=?",
                              (name.strip(), unit.strip() or "pcs", hsn.strip(), gst, price, cost, int(mn), sel["id"])):
                        audit("EDIT_PRODUCT", name.strip())
                        st.success("Saved.")
                        st.rerun()
                    else:
                        st.error("Update failed (duplicate name?).")


# =========================================================
# CUSTOMERS
# =========================================================

def customers_ui():
    page_header("Customers", "Credit limits and outstanding balances", "users")

    with st.expander("Add customer"):
        with st.form("add_cust", clear_on_submit=True):
            name = st.text_input("Name")
            ph = st.text_input("Phone (10 digits)")
            lim = st.number_input("Credit limit", min_value=0.0, step=1000.0, value=50000.0)
            if st.form_submit_button("Add customer"):
                ph, name = ph.strip(), name.strip()
                if not name or not ph.isdigit() or len(ph) < 10:
                    st.error("Enter a name and a valid phone number (digits only).")
                elif db.run("INSERT INTO customers VALUES(?,?,?,?)", (ph, name, lim, today_str())):
                    audit("ADD_CUSTOMER", ph)
                    st.success("Customer added.")
                else:
                    st.error("Could not add (this phone number may already exist).")

    data = qdf("""SELECT c.phone, c.name, c.credit_limit, c.joined,
              COALESCE((SELECT SUM(due) FROM transactions t WHERE t.phone=c.phone AND t.type='SALE'),0)
            - COALESCE((SELECT SUM(amount) FROM payments p WHERE p.phone=c.phone),0) AS outstanding
           FROM customers c ORDER BY c.name""")
    if data.empty:
        st.info("No customers yet.")
        return
    show_df(data)

    if st.session_state.get("role") == "admin":
        with st.expander("Change a credit limit"):
            labels = {f"{r.name} ({r.phone})": r for r in data.itertuples()}
            sel = labels[st.selectbox("Customer", list(labels.keys()), key="lim_sel")]
            with st.form("lim_form"):
                nl = st.number_input("New credit limit", min_value=0.0, step=1000.0, value=float(sel.credit_limit))
                if st.form_submit_button("Update limit"):
                    db.run("UPDATE customers SET credit_limit=? WHERE phone=?", (nl, sel.phone))
                    audit("CREDIT_LIMIT", f"{sel.phone} -> {nl}")
                    st.success("Updated.")
                    st.rerun()


# =========================================================
# COLLECT PAYMENT
# =========================================================

def collections_ui():
    page_header("Collect payment", "Record money received against customer credit", "wallet")

    custs = db.run("SELECT * FROM customers ORDER BY name", fetch=True)
    if not custs:
        st.info("No customers yet.")
        return

    labels = {f"{c['name']} ({c['phone']})": c for c in custs}
    cust = labels[st.selectbox("Customer", list(labels.keys()))]
    owed = outstanding_for(cust["phone"])
    kpi_row([("Outstanding", money(owed), "rupee", "rose" if owed > 0 else "", "Balance due from this customer")])

    if owed > 0:
        with st.form("collect", clear_on_submit=True):
            amt = st.number_input("Amount received", min_value=0.0, max_value=float(owed), step=100.0)
            note = st.text_input("Note (optional)")
            if st.form_submit_button("Record payment"):
                if amt <= 0:
                    st.error("Enter an amount greater than zero.")
                elif db.run("INSERT INTO payments(phone,amount,note,created) VALUES(?,?,?,?)",
                            (cust["phone"], amt, note, str(datetime.datetime.now()))):
                    audit("PAYMENT", f"{cust['phone']} {amt}")
                    st.success("Payment recorded.")
                    st.rerun()
                else:
                    st.error("Could not record payment.")
    elif owed < 0:
        st.info(f"This customer has an advance/credit balance of {money(-owed)}.")
    else:
        st.success("No balance due.")

    hist = qdf("SELECT substr(created,1,16) AS date, amount, note FROM payments WHERE phone=? ORDER BY id DESC",
               (cust["phone"],))
    if not hist.empty:
        section("Payment history", "clock")
        show_df(hist)


# =========================================================
# POS
# =========================================================

def pos_ui():
    page_header("POS terminal", "Fast billing with batch-aware stock and credit control", "cart")

    last = st.session_state.get("last_sale")
    if last:
        st.success("Sale complete. The bill is ready to share.")
        bill_panel(last, "pos_last")
        if st.button("Start a new sale", type="primary"):
            st.session_state.pop("last_sale", None)
            st.rerun()
        st.divider()

    prods = db.run("""SELECT p.*, COALESCE((SELECT SUM(qty) FROM product_batches b WHERE b.product_id=p.id
                   AND b.qty>0 AND (b.expiry IS NULL OR b.expiry>=?)),0) AS sellable
                   FROM products p ORDER BY p.name""", (today_str(),), True)
    prods = [p for p in prods if p["sellable"] > 0]
    custs = db.run("SELECT * FROM customers ORDER BY name", fetch=True)

    if not prods or not custs:
        st.warning("You need at least one customer and one product with sellable stock.")
        return

    pmap = {f"{p['name']}  -  {money(p['price'])}  (stock {p['sellable']})": p for p in prods}
    cmap = {f"{c['name']} ({c['phone']})": c for c in custs}

    c1, c2 = st.columns([1.1, 1])
    with c1:
        cust = cmap[st.selectbox("Customer", list(cmap.keys()))]
        owed = outstanding_for(cust["phone"])
        st.caption(f"Owes {money(owed)} of limit {money(cust['credit_limit'])}  -  "
                   f"available credit {money(max(cust['credit_limit'] - owed, 0))}")
    with c2:
        prod = pmap[st.selectbox("Product", list(pmap.keys()))]
        qty = st.number_input("Quantity", min_value=1, step=1, value=1)

    if "cart" not in st.session_state:
        st.session_state.cart = []

    if st.button("Add to bill", type="primary"):
        in_cart = sum(i["qty"] for i in st.session_state.cart if i["pid"] == prod["id"])
        if in_cart + qty > prod["sellable"]:
            st.error(f"Only {prod['sellable']} sellable ({in_cart} already on this bill).")
        else:
            for i in st.session_state.cart:
                if i["pid"] == prod["id"]:
                    i["qty"] += int(qty)
                    break
            else:
                st.session_state.cart.append({"pid": prod["id"], "name": prod["name"], "qty": int(qty),
                                              "price": prod["price"]})

    cart = st.session_state.cart
    if not cart:
        return

    df = pd.DataFrame(cart)
    df["line_total"] = df.qty * df.price
    section("Current bill", "receipt")
    show_df(df[["name", "qty", "price", "line_total"]])

    total = round(float(df.line_total.sum()), 2)
    kpi_row([("Bill total (incl. GST)", money(total), "receipt", "", f"{len(cart)} item line(s)")])

    cols = st.columns(min(len(cart), 4) + 1)
    for idx, item in enumerate(list(cart)):
        if cols[idx % len(cols)].button(f"Remove {item['name']}", key=f"rm_{idx}"):
            cart.pop(idx)
            st.rerun()
    if st.button("Clear bill"):
        st.session_state.cart = []
        st.rerun()

    paid = st.number_input("Paid now", min_value=0.0, max_value=total, step=100.0, value=0.0)
    st.caption(f"Will be added to credit: {money(total - paid)}")

    if st.button("Finalize sale", type="primary", key="finalize"):
        try:
            txid = finalize_sale(cust["phone"], cart, paid)
        except ValueError as e:
            st.error(str(e))
        except Exception:
            log.exception("Sale failed")
            st.error("Sale failed and was rolled back. Nothing was saved.")
        else:
            st.session_state.cart = []
            st.session_state.last_sale = txid
            st.rerun()


# =========================================================
# SALES HISTORY (bills, returns, voids, customer statement)
# =========================================================

def history_ui():
    page_header("Sales history", "Find any bill, fix mistakes, settle disputes", "clock")
    t1, t2 = st.tabs(["Bills", "Customer statement"])
    with t1:
        _bills_tab()
    with t2:
        _statement_tab()


def _bills_tab():
    today = datetime.date.today()
    c1, c2, c3 = st.columns([1.2, 1, 1])
    rng = c1.date_input("Date range", value=(today - datetime.timedelta(days=30), today))
    if not (isinstance(rng, (tuple, list)) and len(rng) == 2):
        st.info("Pick both a start and an end date.")
        return
    custs = db.run("SELECT phone,name FROM customers ORDER BY name", fetch=True)
    copts = {"All customers": None, **{f"{c['name']} ({c['phone']})": c["phone"] for c in custs}}
    cphone = copts[c2.selectbox("Customer", list(copts.keys()))]
    needle = c3.text_input("Bill number contains").strip().lower()

    q = ("SELECT t.id, COALESCE(t.invoice_no,substr(t.id,1,8)) AS invoice, substr(t.created,1,16) AS date, "
         "COALESCE(c.name,t.phone) AS customer, t.total, t.paid, t.due, t.type AS status "
         "FROM transactions t LEFT JOIN customers c ON c.phone=t.phone "
         "WHERE substr(t.created,1,10) BETWEEN ? AND ?")
    params = [str(rng[0]), str(rng[1])]
    if cphone:
        q += " AND t.phone=?"
        params.append(cphone)
    q += " ORDER BY t.created DESC LIMIT 500"
    df = qdf(q, tuple(params))
    if needle and not df.empty:
        df = df[df["invoice"].str.lower().str.contains(needle, regex=False)]
    if df.empty:
        st.info("No bills match.")
        return

    show_df(df.drop(columns=["id"]))

    labels = {f"{r.invoice}  -  {r.customer}  -  {money(r.total)}  ({r.status})": r for r in df.itertuples()}
    sel = labels[st.selectbox("Open a bill", list(labels.keys()))]
    section(f"Bill {sel.invoice}", "receipt")

    items = qdf("""SELECT i.id, i.product, COALESCE(i.batch_no,'') batch, i.qty, i.price, i.qty*i.price AS amount,
                COALESCE((SELECT SUM(qty) FROM returns r WHERE r.item_id=i.id),0) AS returned
                FROM tx_items i WHERE i.tx_id=? ORDER BY i.id""", (sel.id,))
    show_df(items.drop(columns=["id"]))
    bill_panel(sel.id, f"hist_{sel.id}")

    if sel.status != "SALE":
        info = db.run("SELECT void_reason,voided_by,voided_at FROM transactions WHERE id=?", (sel.id,), True)
        if info:
            st.warning(f"Voided by {info[0]['voided_by']} - {info[0]['void_reason']}")
        return

    with st.expander("Return items from this bill"):
        open_items = items[items["qty"] > items["returned"]]
        if open_items.empty:
            st.caption("Everything on this bill has already been returned.")
        else:
            lab = {f"{r.product} (sold {r.qty}, returned {r.returned})": r for r in open_items.itertuples()}
            it = lab[st.selectbox("Item", list(lab.keys()), key=f"ri_{sel.id}")]
            with st.form(f"ret_{sel.id}"):
                rq = st.number_input("Quantity returned", min_value=1, max_value=int(it.qty - it.returned),
                                     step=1, value=1)
                why = st.text_input("Reason (required)", placeholder="unopened, wrong product ...")
                if st.form_submit_button("Process return"):
                    if not why.strip():
                        st.error("Please enter a reason.")
                    else:
                        try:
                            r = process_return(int(it.id), int(rq), why.strip())
                        except ValueError as e:
                            st.error(str(e))
                        else:
                            st.success(f"Return recorded: {money(r['value'])}. "
                                       f"Credited to customer's account: {money(r['credit'])}. "
                                       f"Cash to hand back: {money(r['cash'])}.")

    with st.expander("Void this whole bill (entered by mistake)"):
        st.caption("Stock goes back to its batch and the customer's credit is reversed. "
                   "Staff can void today's bills; admins can void any bill.")
        with st.form(f"void_{sel.id}"):
            why = st.text_input("Reason (required)", placeholder="wrong quantity, wrong customer ...")
            sure = st.checkbox("I understand this cancels the bill")
            if st.form_submit_button("Void bill"):
                if not why.strip() or not sure:
                    st.error("Enter a reason and tick the confirmation box.")
                else:
                    try:
                        void_sale(sel.id, why.strip())
                    except ValueError as e:
                        st.error(str(e))
                    else:
                        st.success("Bill voided. Re-enter the sale correctly from POS.")
                        st.rerun()


def _statement_tab():
    custs = db.run("SELECT * FROM customers ORDER BY name", fetch=True)
    if not custs:
        st.info("No customers yet.")
        return
    labels = {f"{c['name']} ({c['phone']})": c for c in custs}
    cust = labels[st.selectbox("Customer", list(labels.keys()), key="stmt_cust")]
    ph = cust["phone"]
    kpi_row([("Outstanding", money(outstanding_for(ph)), "rupee", "rose", f"Credit limit {money(cust['credit_limit'])}")])

    section("Itemised purchases", "box")
    c1, c2 = st.columns(2)
    needle = c1.text_input("Product contains", key="stmt_needle").strip().lower()
    minamt = c2.number_input("Line amount at least", min_value=0.0, step=100.0, value=0.0, key="stmt_min")
    items = qdf("""SELECT substr(t.created,1,10) AS date, COALESCE(t.invoice_no,substr(t.id,1,8)) AS bill,
                i.product, COALESCE(i.batch_no,'') AS batch, i.qty, i.price, i.qty*i.price AS amount
                FROM tx_items i JOIN transactions t ON t.id=i.tx_id
                WHERE t.phone=? AND t.type='SALE' ORDER BY t.created DESC""", (ph,))
    if not items.empty:
        if needle:
            items = items[items["product"].str.lower().str.contains(needle, regex=False)]
        items = items[items["amount"] >= minamt]
    show_df(items) if not items.empty else st.info("No purchases match.")

    section("Account ledger", "clock")
    led = qdf("""SELECT substr(t.created,1,16) AS date, 'Bill ' || COALESCE(t.invoice_no,substr(t.id,1,8)) AS entry,
                t.total AS billed, t.paid AS paid_at_sale, t.due AS added_to_credit, 0.0 AS payment
                FROM transactions t WHERE t.phone=? AND t.type='SALE'
                UNION ALL
                SELECT substr(created,1,16), 'Payment' || CASE WHEN COALESCE(note,'')<>'' THEN ' - ' || note ELSE '' END,
                0.0, 0.0, 0.0, amount FROM payments WHERE phone=?
                ORDER BY 1""", (ph, ph))
    if led.empty:
        st.info("No activity yet.")
    else:
        led["balance"] = (led["added_to_credit"] - led["payment"]).cumsum().round(2)
        show_df(led)


# =========================================================
# EXPENSES
# =========================================================

def expense_ui():
    if not require_role("admin"):
        return
    page_header("Expenses", "Rent, transport, salaries and other costs", "wallet")

    with st.form("exp", clear_on_submit=True):
        c1, c2 = st.columns(2)
        cat = c1.text_input("Category")
        amt = c2.number_input("Amount", min_value=0.0, step=10.0)
        if st.form_submit_button("Add expense"):
            if not cat.strip() or amt <= 0:
                st.error("Enter a category and an amount greater than zero.")
            elif db.run("INSERT INTO expenses(amount,category,created) VALUES(?,?,?)",
                        (amt, cat.strip(), str(datetime.datetime.now()))):
                audit("ADD_EXP", f"{cat.strip()} {amt}")
                st.success("Expense added.")
            else:
                st.error("Could not add expense.")

    data = qdf("SELECT * FROM expenses ORDER BY id DESC")
    if not data.empty:
        show_df(data)


# =========================================================
# REPORTS + EXPORT
# =========================================================

def reports_ui():
    if not require_role("admin"):
        return
    page_header("Reports & export", "Monthly Excel for your accountant, GST summary", "download")

    today = datetime.date.today()
    rng = st.date_input("Period", value=(today.replace(day=1), today))
    if not (isinstance(rng, (tuple, list)) and len(rng) == 2):
        st.info("Pick both a start and an end date.")
        return
    start, end = rng

    items = load_items_df(start, end)
    rets = load_returns_df(start, end)
    exp = db.run("SELECT COALESCE(SUM(amount),0) v FROM expenses WHERE substr(created,1,10) BETWEEN ? AND ?",
                 (str(start), str(end)), True)[0]["v"]
    sales = float(items["amount"].sum()) if not items.empty else 0.0
    gross = float(items["profit"].sum()) if not items.empty else 0.0
    ret_val = float(rets["amount"].sum()) if not rets.empty else 0.0
    ret_profit = db.run("SELECT COALESCE(SUM((price-cost)*qty),0) v FROM returns "
                        "WHERE substr(created,1,10) BETWEEN ? AND ?", (str(start), str(end)), True)[0]["v"]

    kpi_row([("Sales", money(sales), "receipt", "", "Before returns"),
             ("Returns", money(ret_val), "alert", "rose", "Refunded / credited"),
             ("Expenses", money(exp), "wallet", "gold", "In this period"),
             ("Net profit", money(gross - ret_profit - exp), "trend", "teal", "After all of the above")])

    section("GST summary (CGST + SGST, after returns)", "clipboard")
    if items.empty:
        st.info("No sales in this period.")
    else:
        show_df(gst_summary(items, rets))
        st.caption("Prices are treated as GST-inclusive. Check HSN codes and rates with your accountant "
                   "before filing returns.")

    try:
        data = build_excel(start, end)
        st.download_button("Download Excel workbook", data,
                           file_name=f"KKG_report_{start}_{end}.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           type="primary")
    except ImportError:
        st.error("Excel export needs the 'openpyxl' package:  pip install openpyxl")


# =========================================================
# BACKUP
# =========================================================

def backup_ui():
    if not require_role("admin"):
        return
    page_header("Backup & safety", "Automatic backups every 12 hours, plus a second copy off this laptop", "shield")

    bs = backup_status()
    last = bs["last"].replace("T", " ") if bs["last"] else "never"
    off = bs["offsite"].replace("T", " ") if bs["offsite"] else "never"
    kpi_row([("Last backup", last, "clock", "" if (bs["age_h"] or 999) < 24 else "rose", f"Saved in: {BACKUP_DIR}"),
             ("Second-folder copy", off, "shield", "gold" if bs["offsite_dir"] else "rose",
              bs["offsite_dir"] or "Not configured")])
    if bs["error"]:
        st.error(f"Last second-folder copy failed: {bs['error']}")

    c1, c2 = st.columns(2)
    if c1.button("Back up now", type="primary"):
        try:
            path = make_backup("manual")
            audit("BACKUP", os.path.basename(path))
            st.success(f"Backup created: {os.path.basename(path)}")
            st.rerun()
        except Exception as e:
            st.error(f"Backup failed: {e}")

    files = sorted(glob.glob(os.path.join(BACKUP_DIR, "kkg_*.db")), reverse=True)
    if files:
        with open(files[0], "rb") as fh:
            c2.download_button("Download latest backup", fh.read(), file_name=os.path.basename(files[0]),
                               mime="application/octet-stream")

    section("Second folder (protects against a dead laptop)", "shield")
    st.caption("Choose a folder that syncs to the cloud (Google Drive for desktop, OneDrive, Dropbox) or a pen drive. "
               "Every backup is copied there automatically.")
    with st.form("bk_dir"):
        d = st.text_input("Folder path", value=get_setting("backup_dir2"),
                          placeholder=r"e.g. C:\Users\Saqib\Google Drive\KKG-backups")
        if st.form_submit_button("Save folder"):
            set_setting("backup_dir2", d.strip())
            audit("SETTING", "backup_dir2")
            st.success("Saved. It will be used from the next backup.")
            st.rerun()

    if files:
        section("Recent backups", "clock")
        show_df(pd.DataFrame({"file": [os.path.basename(f) for f in files[:15]],
                              "size_kb": [round(os.path.getsize(f) / 1024, 1) for f in files[:15]]}))

    with st.expander("How to restore after a crash"):
        st.markdown("1. Close the app.  2. Copy your latest `kkg_..._.db` backup next to `kkg_erp.py`.  "
                    "3. Rename it to `kkg_enterprise.db` (replace the old file).  4. Start the app again.")


# =========================================================
# SETTINGS / USERS / AUDIT
# =========================================================

def settings_ui():
    if not require_role("admin"):
        return
    page_header("Shop settings", "These details are printed on every bill", "settings")
    with st.form("shop_settings"):
        c1, c2 = st.columns(2)
        name = c1.text_input("Shop name", value=get_setting("shop_name"))
        phone = c2.text_input("Phone", value=get_setting("phone"))
        addr = st.text_input("Address", value=get_setting("address"))
        gstin = c1.text_input("GSTIN (leave blank if not registered)", value=get_setting("gstin"))
        lic = c2.text_input("Pesticide / fertiliser licence no.", value=get_setting("licence"))
        foot = st.text_input("Bill footer", value=get_setting("footer"))
        if st.form_submit_button("Save settings"):
            for k, v in (("shop_name", name), ("phone", phone), ("address", addr),
                         ("gstin", gstin.strip().upper()), ("licence", lic), ("footer", foot)):
                set_setting(k, v)
            audit("SETTINGS", "shop details updated")
            st.success("Saved.")


def users_ui():
    if not require_role("admin"):
        return
    page_header("Users", "Who can sign in and what they can do", "key")

    with st.form("add_user", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        u = c1.text_input("Username")
        p = c2.text_input("Password (min 8 characters)", type="password")
        r = c3.selectbox("Role", ROLES, index=1)
        if st.form_submit_button("Create user"):
            if not u.strip() or len(p) < 8:
                st.error("Username required and password must be 8+ characters.")
            elif db.run("INSERT INTO users VALUES(?,?,?)", (u.strip(), hash_pass(p), r)):
                audit("ADD_USER", f"{u.strip()} ({r})")
                st.success("User created.")
            else:
                st.error("Could not create user (username may already exist).")

    show_df(qdf("SELECT username, role FROM users ORDER BY username"))


def audit_ui():
    if not require_role("admin"):
        return
    page_header("Audit log", "Every sale, return, void and setting change", "clipboard")
    df = qdf("SELECT * FROM audit ORDER BY id DESC LIMIT 300")
    show_df(df) if not df.empty else st.info("No entries yet.")


# =========================================================
# ROUTER
# =========================================================

PAGES = {
    "Dashboard": (dashboard, {"admin"}),
    "POS": (pos_ui, {"admin", "staff"}),
    "Sales history": (history_ui, {"admin", "staff"}),
    "Customers": (customers_ui, {"admin", "staff"}),
    "Collect payment": (collections_ui, {"admin", "staff"}),
    "Inventory": (inventory_ui, {"admin", "staff"}),
    "Expenses": (expense_ui, {"admin"}),
    "Reports & export": (reports_ui, {"admin"}),
    "Backup": (backup_ui, {"admin"}),
    "Shop settings": (settings_ui, {"admin"}),
    "Users": (users_ui, {"admin"}),
    "Audit log": (audit_ui, {"admin"}),
}


def main():
    inject_css()

    if "user" not in st.session_state:
        login_ui()
        return

    role = st.session_state.get("role", "staff")

    st.sidebar.markdown(_h(f"""<div class="kkg-brand"><div class="logo">{svg('leaf', 26)}</div>
        <div><b>{esc(get_setting('shop_name'))}</b><span>{esc(META['location'])}</span></div></div>
        <div class="kkg-user">Signed in as <b>{esc(st.session_state.user)}</b> ({esc(role)})</div>"""),
                        unsafe_allow_html=True)

    allowed = [name for name, (_, roles) in PAGES.items() if role in roles]
    menu = st.sidebar.radio("Menu", allowed, label_visibility="collapsed")

    if st.sidebar.button("Sign out"):
        logout()

    PAGES[menu][0]()


if __name__ == "__main__":
    main()
