# =========================================================
# 🚜 KKG ENTERPRISE OS — PHASE 1 INDUSTRIAL CORE (SINGLE FILE)
# Revised: atomic sales, credit enforcement, payment ledger,
# salted password hashing, role checks, first-run admin setup.
# =========================================================

import datetime
import hashlib
import hmac
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager

import pandas as pd
import streamlit as st

# =========================================================
# CONFIG
# =========================================================

st.set_page_config(page_title="KKG Enterprise OS", layout="wide")

DB_FILE = "kkg_enterprise.db"

META = {
    "brand": "Kisan Khidmat Ghar",
    "location": "Chakoora Pulwama",
    "currency": "₹",
}

ROLES = ["admin", "staff"]

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("kkg")


def money(v) -> str:
    return f"{META['currency']}{float(v or 0):,.2f}"


# =========================================================
# DATABASE ENGINE
# =========================================================

@st.cache_resource
def _get_connection():
    # isolation_level=None -> autocommit; transactions are managed explicitly.
    conn = sqlite3.connect(DB_FILE, check_same_thread=False, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class EnterpriseDB:

    def __init__(self):
        self.conn = _get_connection()
        self.lock = threading.RLock()

    def run(self, query, params=(), fetch=False):
        """Single statement. Returns rows (fetch=True) or True/False.
        Errors are logged and reported as [] / False — callers must check."""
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
        """All-or-nothing block. Exceptions roll everything back and re-raise."""
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise


db = EnterpriseDB()

# =========================================================
# SCHEMA
# =========================================================

def init_schema():
    stmts = [
        """CREATE TABLE IF NOT EXISTS users(
            username TEXT PRIMARY KEY,
            password TEXT NOT NULL,
            role TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS products(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            price REAL NOT NULL,
            cost REAL NOT NULL,
            stock INTEGER NOT NULL,
            min_stock INTEGER NOT NULL DEFAULT 5
        )""",
        """CREATE TABLE IF NOT EXISTS customers(
            phone TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            credit_limit REAL NOT NULL,
            joined TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS transactions(
            id TEXT PRIMARY KEY,
            phone TEXT,
            total REAL,
            paid REAL,
            due REAL,
            type TEXT,
            created TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS tx_items(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_id TEXT,
            product TEXT,
            qty INTEGER,
            price REAL,
            cost REAL,
            product_id INTEGER
        )""",
        """CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT NOT NULL,
            amount REAL NOT NULL,
            note TEXT,
            created TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS expenses(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            amount REAL,
            category TEXT,
            created TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS audit(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user TEXT,
            action TEXT,
            details TEXT,
            created TEXT
        )""",
    ]
    for s in stmts:
        db.run(s)

    # Migration: older DBs lack tx_items.product_id
    cols = [r["name"] for r in db.run("PRAGMA table_info(tx_items)", fetch=True)]
    if "product_id" not in cols:
        db.run("ALTER TABLE tx_items ADD COLUMN product_id INTEGER")

    # Product names must be unique (silently skipped if old data has duplicates)
    db.run("CREATE UNIQUE INDEX IF NOT EXISTS idx_products_name "
           "ON products(name COLLATE NOCASE)")
    db.run("CREATE INDEX IF NOT EXISTS idx_tx_phone ON transactions(phone)")
    db.run("CREATE INDEX IF NOT EXISTS idx_pay_phone ON payments(phone)")


init_schema()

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
    # Legacy unsalted SHA-256 (upgraded on successful login)
    legacy = hashlib.sha256(password.encode()).hexdigest()
    return hmac.compare_digest(legacy, stored)


def audit(action, details):
    user = st.session_state.get("user", "system")
    db.run(
        "INSERT INTO audit(user, action, details, created) VALUES(?,?,?,?)",
        (user, action, str(details), str(datetime.datetime.now())),
    )


def require_role(*roles) -> bool:
    if st.session_state.get("role") in roles:
        return True
    st.error("You don't have permission to view this page.")
    return False


# =========================================================
# CREDIT LEDGER
# =========================================================

OUTSTANDING_SQL = """
SELECT
  COALESCE((SELECT SUM(due) FROM transactions WHERE phone=? AND type='SALE'), 0)
- COALESCE((SELECT SUM(amount) FROM payments WHERE phone=?), 0)
"""


def outstanding_for(phone: str) -> float:
    rows = db.run(OUTSTANDING_SQL, (phone, phone), True)
    return round(float(list(rows[0].values())[0]), 2) if rows else 0.0


# =========================================================
# FINANCE ENGINE
# =========================================================

class FinanceEngine:

    @staticmethod
    def _gross_profit(day: str = None) -> float:
        q = ("SELECT COALESCE(SUM((i.price - i.cost) * i.qty), 0) v "
             "FROM tx_items i JOIN transactions t ON t.id = i.tx_id "
             "WHERE t.type='SALE'")
        params = ()
        if day:
            q += " AND substr(t.created,1,10)=?"
            params = (day,)
        return float(db.run(q, params, True)[0]["v"])

    @staticmethod
    def _expenses(day: str = None) -> float:
        q = "SELECT COALESCE(SUM(amount), 0) v FROM expenses"
        params = ()
        if day:
            q += " WHERE substr(created,1,10)=?"
            params = (day,)
        return float(db.run(q, params, True)[0]["v"])

    @staticmethod
    def today_profit() -> float:
        """Gross margin on today's sales minus today's expenses (cost of goods included)."""
        today = str(datetime.date.today())
        return FinanceEngine._gross_profit(today) - FinanceEngine._expenses(today)

    @staticmethod
    def real_profit() -> float:
        return FinanceEngine._gross_profit() - FinanceEngine._expenses()

    @staticmethod
    def total_receivables() -> float:
        r = db.run(
            "SELECT COALESCE((SELECT SUM(due) FROM transactions WHERE type='SALE'),0)"
            " - COALESCE((SELECT SUM(amount) FROM payments),0) AS v", fetch=True)
        return float(r[0]["v"])


# =========================================================
# SALES (ATOMIC)
# =========================================================

def finalize_sale(phone: str, cart: list, paid: float) -> str:
    """Validates stock + credit and writes the whole sale in one transaction.
    Raises ValueError with a user-facing message if anything fails."""
    if not cart:
        raise ValueError("Cart is empty.")

    total = round(sum(i["qty"] * i["price"] for i in cart), 2)
    paid = round(float(paid), 2)
    if paid < 0 or paid > total:
        raise ValueError("Paid amount must be between 0 and the sale total.")
    due = round(total - paid, 2)

    txid = str(uuid.uuid4())
    now = str(datetime.datetime.now())

    with db.transaction() as conn:
        # Stock check (authoritative, inside the lock)
        for it in cart:
            row = conn.execute("SELECT stock FROM products WHERE id=?",
                               (it["pid"],)).fetchone()
            if row is None:
                raise ValueError(f"Product '{it['name']}' no longer exists.")
            if row[0] < it["qty"]:
                raise ValueError(
                    f"Insufficient stock for '{it['name']}' (available {row[0]}).")

        # Credit check
        if due > 0:
            cust = conn.execute("SELECT credit_limit FROM customers WHERE phone=?",
                                (phone,)).fetchone()
            if cust is None:
                raise ValueError("Customer not found.")
            owed = conn.execute(OUTSTANDING_SQL, (phone, phone)).fetchone()[0]
            if owed + due > cust[0] + 1e-9:
                raise ValueError(
                    f"Credit limit exceeded: limit {money(cust[0])}, "
                    f"already owes {money(owed)}, this sale adds {money(due)}.")

        conn.execute(
            "INSERT INTO transactions(id, phone, total, paid, due, type, created) "
            "VALUES(?,?,?,?,?,?,?)",
            (txid, phone, total, paid, due, "SALE", now))

        for it in cart:
            conn.execute(
                "INSERT INTO tx_items(tx_id, product, qty, price, cost, product_id) "
                "VALUES(?,?,?,?,?,?)",
                (txid, it["name"], it["qty"], it["price"], it["cost"], it["pid"]))
            conn.execute("UPDATE products SET stock = stock - ? WHERE id=?",
                         (it["qty"], it["pid"]))

    audit("SALE", f"{txid} total={total} paid={paid} due={due}")
    return txid


# =========================================================
# AUTH
# =========================================================

def first_run_setup_ui():
    st.title("🛠️ First-time Setup")
    st.info("No users exist yet. Create the administrator account.")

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
            elif db.run("INSERT INTO users VALUES(?,?,?)",
                        (u.strip(), hash_pass(p1), "admin")):
                audit("CREATE_ADMIN", u.strip())
                st.success("Admin created. Please log in.")
                st.rerun()
            else:
                st.error("Could not create the admin user.")


def login_ui():
    has_users = db.run("SELECT COUNT(*) n FROM users", fetch=True)[0]["n"] > 0
    if not has_users:
        first_run_setup_ui()
        return

    st.title("🔐 KKG Enterprise Login")

    with st.form("login"):
        u = st.text_input("User")
        p = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Login")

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
            st.error("Invalid login")


def logout():
    audit("LOGOUT", st.session_state.get("user"))
    for k in ("user", "role", "cart", "flash"):
        st.session_state.pop(k, None)
    st.rerun()


# =========================================================
# DASHBOARD (admin)
# =========================================================

def dashboard():
    if not require_role("admin"):
        return

    st.title("🚀 Business Command Center")

    c1, c2, c3 = st.columns(3)
    c1.metric("Today Net Profit", money(FinanceEngine.today_profit()))
    c2.metric("All-time Net Profit", money(FinanceEngine.real_profit()))
    c3.metric("Money Owed by Customers", money(FinanceEngine.total_receivables()))

    low = db.run("SELECT name, stock, min_stock FROM products "
                 "WHERE stock <= min_stock ORDER BY stock", fetch=True)
    st.subheader(f"⚠️ Low stock ({len(low)})")
    if low:
        st.dataframe(pd.DataFrame(low), hide_index=True, use_container_width=True)
    else:
        st.caption("All products are above their minimum level.")


# =========================================================
# INVENTORY
# =========================================================

def inventory_ui():
    st.header("📦 Inventory")
    is_admin = st.session_state.get("role") == "admin"

    if is_admin:
        with st.expander("➕ Add product"):
            with st.form("add_prod", clear_on_submit=True):
                n = st.text_input("Name")
                p = st.number_input("Selling price", min_value=0.0, step=1.0)
                c = st.number_input("Cost price", min_value=0.0, step=1.0)
                s = st.number_input("Opening stock", min_value=0, step=1, value=0)
                m = st.number_input("Minimum stock alert", min_value=0, step=1, value=5)
                if st.form_submit_button("Add"):
                    n = n.strip()
                    if not n:
                        st.error("Name is required.")
                    elif p < c:
                        st.error("Selling price is below cost price — check the values.")
                    elif db.run("INSERT INTO products(name, price, cost, stock, min_stock) "
                                "VALUES(?,?,?,?,?)", (n, p, c, int(s), int(m))):
                        audit("ADD_PRODUCT", n)
                        st.success("Added")
                    else:
                        st.error("Could not add (a product with this name may already exist).")

    prods = db.run("SELECT * FROM products ORDER BY name", fetch=True)
    if not prods:
        st.info("No products yet.")
        return

    st.dataframe(pd.DataFrame(prods), hide_index=True, use_container_width=True)

    if is_admin:
        with st.expander("✏️ Edit / restock product"):
            labels = {f"{p['name']} (id {p['id']})": p for p in prods}
            sel = labels[st.selectbox("Product", list(labels.keys()))]
            with st.form("edit_prod"):
                price = st.number_input("Selling price", min_value=0.0, step=1.0,
                                        value=float(sel["price"]))
                cost = st.number_input("Cost price", min_value=0.0, step=1.0,
                                       value=float(sel["cost"]))
                min_stock = st.number_input("Minimum stock alert", min_value=0, step=1,
                                            value=int(sel["min_stock"]))
                add_qty = st.number_input("Add stock (received)", min_value=0, step=1, value=0)
                if st.form_submit_button("Save"):
                    if db.run("UPDATE products SET price=?, cost=?, min_stock=?, "
                              "stock = stock + ? WHERE id=?",
                              (price, cost, int(min_stock), int(add_qty), sel["id"])):
                        audit("EDIT_PRODUCT", f"{sel['name']} +{int(add_qty)}")
                        st.success("Saved")
                        st.rerun()
                    else:
                        st.error("Update failed.")


# =========================================================
# CUSTOMERS
# =========================================================

def customers_ui():
    st.header("👥 Customers")

    with st.expander("➕ Add customer"):
        with st.form("add_cust", clear_on_submit=True):
            name = st.text_input("Name")
            ph = st.text_input("Phone")
            lim = st.number_input("Credit limit", min_value=0.0, step=1000.0, value=50000.0)
            if st.form_submit_button("Add"):
                ph, name = ph.strip(), name.strip()
                if not name or not ph.isdigit() or len(ph) < 10:
                    st.error("Enter a name and a valid phone number (digits only, 10+).")
                elif db.run("INSERT INTO customers VALUES(?,?,?,?)",
                            (ph, name, lim, str(datetime.date.today()))):
                    audit("ADD_CUSTOMER", ph)
                    st.success("Added")
                else:
                    st.error("Could not add (this phone number may already exist).")

    data = db.run(
        """SELECT c.phone, c.name, c.credit_limit, c.joined,
              COALESCE((SELECT SUM(due) FROM transactions t
                        WHERE t.phone=c.phone AND t.type='SALE'),0)
            - COALESCE((SELECT SUM(amount) FROM payments p WHERE p.phone=c.phone),0)
              AS outstanding
           FROM customers c ORDER BY c.name""", fetch=True)
    if data:
        st.dataframe(pd.DataFrame(data), hide_index=True, use_container_width=True)
    else:
        st.info("No customers yet.")


# =========================================================
# COLLECTIONS (credit payments)
# =========================================================

def collections_ui():
    st.header("💰 Collect Payment")

    custs = db.run("SELECT * FROM customers ORDER BY name", fetch=True)
    if not custs:
        st.info("No customers yet.")
        return

    labels = {f"{c['name']} ({c['phone']})": c for c in custs}
    cust = labels[st.selectbox("Customer", list(labels.keys()))]
    owed = outstanding_for(cust["phone"])

    st.metric("Outstanding", money(owed))

    if owed > 0:
        with st.form("collect", clear_on_submit=True):
            amt = st.number_input("Amount received", min_value=0.0,
                                  max_value=float(owed), step=100.0)
            note = st.text_input("Note (optional)")
            if st.form_submit_button("Record payment"):
                if amt <= 0:
                    st.error("Enter an amount greater than zero.")
                elif db.run("INSERT INTO payments(phone, amount, note, created) "
                            "VALUES(?,?,?,?)",
                            (cust["phone"], amt, note, str(datetime.datetime.now()))):
                    audit("PAYMENT", f"{cust['phone']} {amt}")
                    st.success("Payment recorded")
                    st.rerun()
                else:
                    st.error("Could not record payment.")
    else:
        st.success("No balance due.")

    hist = db.run("SELECT created, amount, note FROM payments WHERE phone=? "
                  "ORDER BY id DESC", (cust["phone"],), True)
    if hist:
        st.subheader("Payment history")
        st.dataframe(pd.DataFrame(hist), hide_index=True, use_container_width=True)


# =========================================================
# POS
# =========================================================

def pos_ui():
    st.header("🛒 POS Terminal")

    if "flash" in st.session_state:
        st.success(st.session_state.pop("flash"))

    prods = db.run("SELECT * FROM products WHERE stock > 0 ORDER BY name", fetch=True)
    custs = db.run("SELECT * FROM customers ORDER BY name", fetch=True)

    if not prods or not custs:
        st.warning("Need at least one customer and one product in stock.")
        return

    pmap = {f"{p['name']} — {money(p['price'])} (stock {p['stock']})": p for p in prods}
    cmap = {f"{c['name']} ({c['phone']})": c for c in custs}

    cust = cmap[st.selectbox("Customer", list(cmap.keys()))]
    owed = outstanding_for(cust["phone"])
    st.caption(f"Owes {money(owed)} of limit {money(cust['credit_limit'])} "
               f"— available credit {money(max(cust['credit_limit'] - owed, 0))}")

    prod = pmap[st.selectbox("Product", list(pmap.keys()))]
    qty = st.number_input("Qty", min_value=1, step=1, value=1)

    if "cart" not in st.session_state:
        st.session_state.cart = []

    if st.button("Add Item"):
        in_cart = sum(i["qty"] for i in st.session_state.cart if i["pid"] == prod["id"])
        if in_cart + qty > prod["stock"]:
            st.error(f"Only {prod['stock']} in stock ({in_cart} already in cart).")
        else:
            for i in st.session_state.cart:
                if i["pid"] == prod["id"]:
                    i["qty"] += int(qty)
                    break
            else:
                st.session_state.cart.append({
                    "pid": prod["id"], "name": prod["name"], "qty": int(qty),
                    "price": prod["price"], "cost": prod["cost"],
                })

    cart = st.session_state.cart
    if not cart:
        return

    df = pd.DataFrame(cart)
    df["line_total"] = df.qty * df.price
    st.dataframe(df[["name", "qty", "price", "line_total"]],
                 hide_index=True, use_container_width=True)

    total = round(float(df.line_total.sum()), 2)
    st.subheader(f"Total: {money(total)}")

    cols = st.columns(min(len(cart), 4) + 1)
    for idx, item in enumerate(list(cart)):
        if cols[idx % len(cols)].button(f"✖ {item['name']}", key=f"rm_{idx}"):
            cart.pop(idx)
            st.rerun()
    if st.button("Clear cart"):
        st.session_state.cart = []
        st.rerun()

    paid = st.number_input("Paid now", min_value=0.0, max_value=total,
                           step=100.0, value=0.0)
    st.caption(f"Will be added to credit: {money(total - paid)}")

    if st.button("Finalize Sale", type="primary"):
        try:
            txid = finalize_sale(cust["phone"], cart, paid)
        except ValueError as e:
            st.error(str(e))
        except Exception:
            log.exception("Sale failed")
            st.error("Sale failed and was rolled back. Nothing was saved.")
        else:
            st.session_state.cart = []
            st.session_state.flash = f"Sale complete ({txid[:8]})"
            st.rerun()


# =========================================================
# EXPENSES (admin)
# =========================================================

def expense_ui():
    if not require_role("admin"):
        return

    st.header("💸 Expenses")

    with st.form("exp", clear_on_submit=True):
        cat = st.text_input("Category")
        amt = st.number_input("Amount", min_value=0.0, step=10.0)
        if st.form_submit_button("Add"):
            if not cat.strip() or amt <= 0:
                st.error("Enter a category and an amount greater than zero.")
            elif db.run("INSERT INTO expenses(amount, category, created) VALUES(?,?,?)",
                        (amt, cat.strip(), str(datetime.datetime.now()))):
                audit("ADD_EXP", f"{cat.strip()} {amt}")
                st.success("Added")
            else:
                st.error("Could not add expense.")

    data = db.run("SELECT * FROM expenses ORDER BY id DESC", fetch=True)
    if data:
        st.dataframe(pd.DataFrame(data), hide_index=True, use_container_width=True)


# =========================================================
# USERS + AUDIT (admin)
# =========================================================

def users_ui():
    if not require_role("admin"):
        return

    st.header("🔑 Users")

    with st.form("add_user", clear_on_submit=True):
        u = st.text_input("Username")
        p = st.text_input("Password (min 8 characters)", type="password")
        r = st.selectbox("Role", ROLES, index=1)
        if st.form_submit_button("Create user"):
            if not u.strip() or len(p) < 8:
                st.error("Username required and password must be 8+ characters.")
            elif db.run("INSERT INTO users VALUES(?,?,?)", (u.strip(), hash_pass(p), r)):
                audit("ADD_USER", f"{u.strip()} ({r})")
                st.success("User created")
            else:
                st.error("Could not create user (username may already exist).")

    users = db.run("SELECT username, role FROM users ORDER BY username", fetch=True)
    st.dataframe(pd.DataFrame(users), hide_index=True, use_container_width=True)


def audit_ui():
    if not require_role("admin"):
        return

    st.header("🧾 Audit Log")
    rows = db.run("SELECT * FROM audit ORDER BY id DESC LIMIT 300", fetch=True)
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    else:
        st.info("No entries yet.")


# =========================================================
# MAIN ROUTER
# =========================================================

PAGES = {
    "Dashboard": (dashboard, {"admin"}),
    "POS": (pos_ui, {"admin", "staff"}),
    "Inventory": (inventory_ui, {"admin", "staff"}),
    "Customers": (customers_ui, {"admin", "staff"}),
    "Collect Payment": (collections_ui, {"admin", "staff"}),
    "Expenses": (expense_ui, {"admin"}),
    "Users": (users_ui, {"admin"}),
    "Audit Log": (audit_ui, {"admin"}),
}


def main():
    if "user" not in st.session_state:
        login_ui()
        return

    role = st.session_state.get("role", "staff")

    st.sidebar.title(META["brand"])
    st.sidebar.caption(f"{META['location']}  •  {st.session_state.user} ({role})")

    allowed = [name for name, (_, roles) in PAGES.items() if role in roles]
    menu = st.sidebar.radio("Menu", allowed)

    if st.sidebar.button("Logout"):
        logout()

    PAGES[menu][0]()


# =========================================================

if __name__ == "__main__":
    main()
