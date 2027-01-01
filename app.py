"""ERP with user accounts: POS main screen + Inventory with categories inside Inventory.

Two roles:
  admin   - everything, including deletes, edits, voids, sets and account management
  cashier - sell, restock (stock in), add fresh products, view inventory and sales
Run:  python3 app.py          -> http://127.0.0.1:5000
"""
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import time
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from flask import Flask, abort, g, has_request_context, jsonify, redirect, render_template, request, session, url_for
from flask import flash as flask_flash
from werkzeug.local import LocalProxy
from werkzeug.security import check_password_hash, generate_password_hash

from translations import MN, MN_PATTERNS

BASE = Path(__file__).resolve().parent


def load_dotenv():
    """Local-only .env loader; Vercel sets real environment variables instead."""
    path = BASE / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            # 'KEY=value   # note' -> 'value' (as .env.example writes them); quotes optional
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            os.environ.setdefault(key.strip(), value)


load_dotenv()
DB_PATH = Path(os.environ.get("ERP_DB") or (BASE / "erp.db"))
# Turso/libsql takes over as soon as TURSO_URL is set (alias: TURSO_DATABASE_URL).
# strip(): a space or line break pasted along with the value is easy to miss in a web form.
TURSO_URL = (os.environ.get("TURSO_URL") or os.environ.get("TURSO_DATABASE_URL") or "").strip()
TURSO_TOKEN = (os.environ.get("TURSO_TOKEN") or os.environ.get("TURSO_AUTH_TOKEN") or "").strip()
ON_VERCEL = bool(os.environ.get("VERCEL"))
if ON_VERCEL and not TURSO_URL:
    raise RuntimeError("TURSO_URL is not set. Vercel keeps no files, so the shop needs a Turso database: "
                       "add TURSO_URL and TURSO_TOKEN under Settings - Environment Variables, then redeploy.")
CURRENCY = "₮"
VAT_PERCENT = 10.0


SHOP_TZ_NAME = os.environ.get("ERP_TZ") or "Asia/Ulaanbaatar"
try:
    from zoneinfo import ZoneInfo
    SHOP_TZ = ZoneInfo(SHOP_TZ_NAME)
except Exception:                     # no tz database at all - fall back to the server clock
    SHOP_TZ = None


def now_local():
    """Shop-local time, in the same text format SQLite's datetime() writes.

    SQLite's datetime('now','localtime') means the *server's* zone - UTC on Vercel and
    Turso - so every timestamp is written from here instead (ERP_TZ, default Ulaanbaatar)."""
    return datetime.now(SHOP_TZ).strftime("%Y-%m-%d %H:%M:%S")


def whole(value):
    """Money is whole tögrög, stored as INTEGER. Half rounds up (12.5 -> 13), not to
    even the way round() does, so a fee or VAT share is never a surprise."""
    from decimal import Decimal, ROUND_HALF_UP
    return int(Decimal(str(value or 0)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def money(value):
    """1900000 -> '1,900,000₮'"""
    return f"{whole(value):,}{CURRENCY}"



PUBLIC = os.environ.get("ERP_PUBLIC") == "1" or ON_VERCEL
# Off unless asked for: the Werkzeug debugger is a remote Python console for anyone who
# can reach the port (ERP_HOST=0.0.0.0 on a shop network, for one).
DEBUG_MODE = os.environ.get("ERP_DEBUG") == "1" and not PUBLIC
PASSWORD = os.environ.get("ERP_PASSWORD") or ""

app = Flask(__name__)
app.secret_key = os.environ.get("ERP_SECRET_KEY") or None     # None: see stored_secret_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=PUBLIC)

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; "
       "base-uri 'self'; object-src 'none'")


# ------------------------------------------------------------------ language
# English is the source text; translations.py maps it to Mongolian. Messages built with
# values in them ("Sale SALE-00012 recorded - 25,000₮.") are matched against patterns,
# so the code keeps writing plain English and only flash()/JSON errors/templates translate.
LANGS = ("en", "mn")
LANG_COOKIE = "erp-lang"


def lang():
    if not has_request_context():
        return "en"
    value = request.cookies.get(LANG_COOKIE)
    return value if value in LANGS else "en"


def _compile_patterns(table):
    out = []
    for english, mongolian in table.items():
        parts = re.split(r"\{(\w+)\}", english)
        rx = "".join(re.escape(x) if i % 2 == 0 else f"(?P<{x}>.+?)" for i, x in enumerate(parts))
        fixed = sum(len(x) for x in parts[::2])
        out.append((fixed, re.compile(rx + r"\Z", re.S), mongolian))
    # most fixed text first, so "Refund everything ({amount})" wins over "Refund {ref}"
    return [(rx, target) for _, rx, target in sorted(out, key=lambda t: -t[0])]


MN_RX = _compile_patterns(MN_PATTERNS)


@lru_cache(maxsize=4096)
def to_mn(text):
    if text in MN:
        return MN[text]
    for rx, target in MN_RX:
        m = rx.match(text)
        if m:
            # values that are themselves known words (a payment method, a role) translate too
            return target.format(**{k: MN.get(v, v) for k, v in m.groupdict().items()})
    if " | " in text:
        return " | ".join(to_mn(part) for part in text.split(" | "))
    return text


def tr(text, **values):
    """Translate for the current request. tr("{n} left", n=3) fills values after."""
    if text is None:
        return ""
    text = str(text)
    if lang() == "mn":
        text = to_mn(text)
    return text.format(**values) if values else text


def flash(message, category="message"):
    flask_flash(tr(message), category)


@app.route("/lang/<code>")
def set_lang(code):
    resp = redirect(safe_next(request.args.get("next")) or url_for("pos"))
    if code in LANGS:
        resp.set_cookie(LANG_COOKIE, code, max_age=365 * 86400, samesite="Lax", secure=PUBLIC)
    return resp


@app.after_request
def translate_json_error(resp):
    """fetch() callers show data.error as is - translate it on the way out."""
    if lang() != "en" and resp.is_json:
        data = resp.get_json(silent=True)
        if isinstance(data, dict) and isinstance(data.get("error"), str):
            data["error"] = tr(data["error"])
            resp.set_data(json.dumps(data))
    return resp


app.jinja_env.globals["_"] = tr
app.jinja_env.filters["tr"] = tr


@app.after_request
def security_headers(resp):
    """The templates use inline script and inline style, so 'unsafe-inline' stays -
    but nothing here may reach off-box, frame itself, or be sniffed as another type."""
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    if request.endpoint == "static" and resp.status_code in (200, 304):
        # A versioned address (?v=<content hash>) never changes what it holds, and neither does a
        # font: browsers keep them, and Vercel serves them from its edge without waking Python.
        if request.args.get("v") or request.path.startswith("/static/fonts/"):
            resp.headers["Cache-Control"] = "public, max-age=31536000, s-maxage=31536000, immutable"
    if resp.mimetype == "text/html":
        # Back/Forward (mouse 4/5) must show the till as it is now, never a saved copy of a
        # finished sale - and after logout, Back must not show the shop's data.
        resp.headers["Cache-Control"] = "no-store"
    return resp


def error_page(msg, code):
    """Our own page (or JSON for the till) instead of the server's bare English one. It must
    come out even when the database is what broke."""
    if wants_json():
        return jsonify(ok=False, error=msg), code
    try:
        return render_template("error.html", msg=msg), code
    except Exception:
        app.logger.exception("error page fell back to plain HTML")
        from markupsafe import escape
        return (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                f'<title>ERP</title><body style="font:16px system-ui;max-width:26rem;margin:20vh auto;padding:0 1rem">'
                f'<p>{escape(tr(msg))}</p><p><a href="/pos">{escape(tr("Back to the till"))}</a></p>'), code


@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(OverflowError)       # a 20-digit number in an address or a box: no such record
def not_found(exc):
    return error_page("That page or record was not found.", getattr(exc, "code", None) or 404)


@app.errorhandler(500)
def server_error(_exc):
    return error_page("The server had a problem. Check whether your last step was saved, then try again.", 500)


def wants_json():
    """True when the caller is fetch(), not a browser navigating."""
    return (request.headers.get("X-FX") == "1"
            or request.headers.get("X-Requested-With") == "xhr"
            or (request.headers.get("Accept") or "").startswith("application/json"))


# ------------------------------------------------------- login rate limiting
LOGIN_MAX_FAILS = int(os.environ.get("ERP_LOGIN_MAX_FAILS") or 5)
LOGIN_WINDOW = int(os.environ.get("ERP_LOGIN_WINDOW") or 300)
LOGIN_LOCK_BASE = int(os.environ.get("ERP_LOGIN_LOCK_SECONDS") or 30)
LOCK_CAP = 3600           # never lock anyone out for more than an hour at a time


def client_ip():
    """The caller's address for throttling.

    X-Forwarded-For is whatever the client typed, so it is never trusted by itself.
    On Vercel the edge overwrites X-Real-IP / X-Vercel-Forwarded-For with the real
    address; behind another proxy set ERP_TRUST_PROXY=1 to use the last hop it added."""
    if os.environ.get("VERCEL"):
        for header in ("X-Vercel-Forwarded-For", "X-Real-IP"):
            value = (request.headers.get(header) or "").split(",")[0].strip()
            if value:
                return value
    if os.environ.get("ERP_TRUST_PROXY") == "1":
        hops = [h.strip() for h in (request.headers.get("X-Forwarded-For") or "").split(",")]
        if hops and hops[-1]:
            return hops[-1]
    return request.remote_addr or "?"


def throttle_left(key):
    """Seconds left on a lockout, or None when the caller may try.

    Kept in the database, not in memory: on Vercel every cold start and every
    parallel instance would otherwise hand an attacker a fresh set of tries."""
    row = db().execute("SELECT locked FROM login_throttle WHERE key = ?", (key,)).fetchone()
    now = time.time()
    if row is not None and row["locked"] and now < row["locked"]:
        return int(row["locked"] - now) + 1
    return None


def throttle_fail(key):
    d = db()
    row = d.execute("SELECT fails, started FROM login_throttle WHERE key = ?", (key,)).fetchone()
    now = time.time()
    fails, started = (row["fails"], row["started"]) if row is not None else (0, now)
    if now - started > LOGIN_WINDOW:
        fails, started = 0, now
    fails += 1
    locked = 0.0
    if fails >= LOGIN_MAX_FAILS:
        locked = now + min(LOGIN_LOCK_BASE * 2 ** min(fails - LOGIN_MAX_FAILS, 12), LOCK_CAP)
    d.execute("INSERT INTO login_throttle (key, fails, started, locked) VALUES (?, ?, ?, ?)"
              " ON CONFLICT(key) DO UPDATE SET fails = excluded.fails,"
              " started = excluded.started, locked = excluded.locked",
              (key, fails, started, locked))
    # old rows would pile up forever otherwise
    d.execute("DELETE FROM login_throttle WHERE started < ? AND locked < ?",
              (now - 86400, now))
    d.commit()
    app.logger.warning("failed attempt for %s (%d in %ds window)", key, fails, LOGIN_WINDOW)
    return locked


def throttle_clear(key):
    db().execute("DELETE FROM login_throttle WHERE key = ?", (key,))
    db().commit()


# ------------------------------------------------------------------- accounts
ROLES = ("admin", "cashier")
USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{2,31}\Z")
MIN_PASSWORD_LEN = 6


def seed_users(conn):
    """First run: create one admin so the shop opens with a known login.
    Password order: ERP_ADMIN_PASSWORD, then the old ERP_PASSWORD, then generated."""
    if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        return
    name = (os.environ.get("ERP_ADMIN_USER") or "admin").strip().lower()
    if not USERNAME_RE.match(name):
        name = "admin"
    password = os.environ.get("ERP_ADMIN_PASSWORD") or PASSWORD
    generated = not password
    if generated:
        password = secrets.token_urlsafe(9)
    conn.execute("INSERT INTO users (username, pass_hash, role, created_at) VALUES (?, ?, 'admin', ?)",
                 (name, generate_password_hash(password), now_local()))
    conn.commit()
    app.logger.info("seeded admin account '%s' from %s", name,
                    "ERP_ADMIN_PASSWORD" if os.environ.get("ERP_ADMIN_PASSWORD")
                    else "ERP_PASSWORD" if PASSWORD else "a generated password")
    if generated:
        app.logger.warning("created admin account '%s' with password '%s' - "
                           "log in and change it under Accounts.", name, password)


def current_user():
    """The logged-in user straight from the DB (cached per request), or None.
    Disabling an account locks its session out on the very next request."""
    if "user" in g:
        return g.user or None
    g.user = False
    if session.get("authed") and session.get("uid"):
        # the trial date rides along: it is needed on every request and costs no extra trip
        row = db().execute("SELECT id, username, role, active, (SELECT value FROM meta WHERE key = 'trial_until')"
                           " AS trial_until FROM users WHERE id = ?", (session["uid"],)).fetchone()
        if row is not None and row["active"]:
            g.user = row
            # Only when it differs: any write here sends the whole cookie back, cart included, and
            # a search answered late would then undo what was rung up since it was sent.
            for key, value in (("uname", row["username"]), ("role", row["role"])):
                if session.get(key) != value:
                    session[key] = value
    return g.user or None


def safe_next(nxt):
    """Only ever redirect to a path on this app - never to another host."""
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else None


@app.before_request
def login_gate():
    """Every page needs a logged-in account; only login/logout/static are public."""
    if request.endpoint in ("login", "logout", "static", "set_lang"):
        return None
    if current_user():
        return None
    if wants_json():             # a till tap: say so, instead of handing the script a login page
        return jsonify(ok=False, error="You are logged out - reload the page and log in again."), 401
    # only a page can be gone back to; /pos/checkout and friends answer nothing but POST
    return redirect(url_for("login", nxt=request.path if request.method == "GET" else None))


# ---------------------------------------------------------------------- trial
# A new shop runs for TRIAL_DAYS days, then shows only the unlock page until the master password
# is typed once. meta.trial_until holds the last day it works ('2027-01-15'), or 'unlocked'.
# No such row: a shop from before trials existed - it is never locked.
TRIAL_DAYS = 14
# Only the hash is kept. To change the password, replace it with the output of:
#   python3 -c "from werkzeug.security import generate_password_hash as h; import getpass; print(h(getpass.getpass()))"
MASTER_HASH = "scrypt:32768:8:1$lyldx4VCUcBd9DPN$435bd7df04a5b7a4065bb14ce31bd952ee48d5595dc62c1853f3309052d1b20b5fb0362c9380cfb294bbc7a1f54f9d991047168a8b8e44c4bf48a129aaa9931b"


def start_trial(conn):
    """Called first thing on a database, before any table is made: a shop that already has
    products tables was running before and gets no trial."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'products'").fetchone():
        return
    last_day = date.fromisoformat(now_local()[:10]) + timedelta(days=TRIAL_DAYS)
    conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('trial_until', ?)", (last_day.isoformat(),))
    conn.commit()


def trial_left():
    """Days the trial still has (0 = today is the last one, negative = over), or None: no limit.
    It ends with the shop's day, never in the middle of a sale."""
    user = current_user()
    until = user["trial_until"] if user is not None else None
    if not until or until == "unlocked":
        return None
    return (date.fromisoformat(until) - date.fromisoformat(now_local()[:10])).days


@app.before_request
def trial_gate():
    """Runs after login_gate, so there is a user here."""
    if request.endpoint in ("login", "logout", "static", "set_lang", "unlock"):
        return None
    left = trial_left()
    if left is None or left >= 0:
        return None
    if wants_json():
        return jsonify(ok=False, error="The trial has ended - reload the page to unlock the program.",
                       code="TRIAL_ENDED"), 402
    return redirect(url_for("unlock"))


@app.route("/unlock", methods=["GET", "POST"])
def unlock():
    left = trial_left()
    if left is None:
        return redirect(url_for("pos"))
    status = 200
    if request.method == "POST":
        key = "unlock:" + client_ip()
        wait = throttle_left(key)
        if wait:
            flash(f"Too many wrong passwords. Try again in {wait}s.", "error")
            status = 429
        elif check_password_hash(MASTER_HASH, (request.form.get("master") or "").strip()):
            throttle_clear(key)
            db().execute("UPDATE meta SET value = 'unlocked' WHERE key = 'trial_until'")
            db().commit()
            app.logger.info("unlocked by %s", actor())
            flash("Unlocked. There is no time limit any more.", "ok")
            return redirect(url_for("pos"))
        else:
            throttle_fail(key)
            flash("Wrong password.", "error")
    return render_template("unlock.html", left=left, until=current_user()["trial_until"]), status


@app.route("/login", methods=["GET", "POST"])
def login():
    nxt = safe_next(request.args.get("nxt")) or url_for("pos")
    if request.method == "POST":
        ip = "login:" + client_ip()
        left = throttle_left(ip)
        if left:
            app.logger.warning("login throttled for %s - %ds left", ip, left)
            flash(f"Too many wrong logins. Try again in {left}s.", "error")
            return render_template("login.html", nxt=nxt), 429
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        row = db().execute("SELECT id, username, role, pass_hash FROM users"
                           " WHERE username = ? AND active = 1", (username,)).fetchone()
        if row is not None and check_password_hash(row["pass_hash"], password):
            throttle_clear(ip)
            session.clear()
            session["authed"] = True
            session["uid"] = row["id"]
            session["uname"] = row["username"]
            session["role"] = row["role"]
            session["csrf"] = secrets.token_hex(16)   # fresh token per login
            session["once"] = secrets.token_hex(12)
            session["cart"] = {}           # every cashier starts on a clean till
            session["sets"] = {}
            session["payments"] = []
            db().execute("UPDATE users SET last_login = ? WHERE id = ?",
                         (now_local(), row["id"]))
            db().commit()
            return redirect(safe_next(request.form.get("nxt")) or nxt)
        throttle_fail(ip)
        flash("Wrong username or password.", "error")
    return render_template("login.html", nxt=nxt)


@app.route("/logout")
def logout():
    for key in ("authed", "uid", "uname", "role", "admin_until",
                "cart", "sets", "payments", "customer"):
        session.pop(key, None)
    return redirect(url_for("login"))


# ------------------------------------------------- CSRF + admin PIN (tier 2)
# The manager PIN is its own secret. Older setups only had ERP_ADMIN_PASSWORD (which is
# also the seeded admin's login password); it still works as the PIN until a separate
# ERP_MANAGER_PIN is set, with a warning, so an existing shop keeps working.
ADMIN_PASSWORD = os.environ.get("ERP_MANAGER_PIN") or os.environ.get("ERP_ADMIN_PASSWORD") or ""
if ADMIN_PASSWORD and not os.environ.get("ERP_MANAGER_PIN"):
    app.logger.warning("manager PIN falls back to ERP_ADMIN_PASSWORD - set ERP_MANAGER_PIN "
                       "so the PIN is not also the admin account's password")
ADMIN_WINDOW = int(os.environ.get("ERP_ADMIN_WINDOW") or 900)
MAX_CART_LINES = int(os.environ.get("ERP_MAX_CART_LINES") or 60)
MAX_QTY_PER_LINE = int(os.environ.get("ERP_MAX_QTY_PER_LINE") or 999)
HELD_SCHEMA = 1        # bump when the held-cart blob layout changes; resume refuses mismatches


ADMIN_ONLY = {"product_edit", "product_delete", "product_purge", "product_restore",
              "category_edit", "category_delete", "set_new", "set_edit", "set_delete",
              "sale_void", "sale_refund", "accounts", "account_new", "account_update", "account_toggle",
              "account_delete", "logs", "shop_settings", "stall_new", "stall_update", "stall_delete", "loan_cancel", "sales_export",
              "inventory_import", "inventory_import_template", "inventory_import_read",
              "inventory_import_check", "inventory_import_apply"}

@app.before_request
def csrf_gate():
    """Admin pages are gated on GET too (a cashier never sees the form), and the
    session token must come back on every mutating request (form field or header)."""
    if request.endpoint == "static":
        return None              # touching the session would make every style and font uncacheable
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    if "once" not in session:
        session["once"] = secrets.token_hex(12)     # see once_statement()
    # The token check comes first and applies to admin routes too - an admin
    # session must never be able to delete or void on a forged request.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token") or ""
        if not hmac.compare_digest(sent.encode(), session.get("csrf", "").encode()):
            msg = "Session expired - reload the page and try again."
            if wants_json():
                return jsonify(ok=False, error=msg), 400
            return render_template("error.html", msg=msg), 400
    if request.endpoint in ADMIN_ONLY:
        return admin_gate()
    return None


def is_admin():
    """Admin by account role, or by manager-PIN escalation unlocked earlier (admin_gate)."""
    user = current_user()
    if user is not None and user["role"] == "admin":
        return True
    until = session.get("admin_until") or 0
    return time.time() < until


def admin_gate():
    """None when the caller may proceed, otherwise the PIN prompt to render."""
    if is_admin():
        return None
    # Body or header only - a PIN in the query string ends up in logs and history.
    sent = request.form.get("admin_pin") or request.headers.get("X-Admin-Pin") or ""
    msg = "Admin PIN required for this action."
    if sent and ADMIN_PASSWORD:
        user = current_user()
        key = f"pin:{user['id'] if user is not None else client_ip()}"
        left = throttle_left(key)
        if left:
            msg = f"Too many wrong PINs. Try again in {left}s."
        elif hmac.compare_digest(sent.encode(), ADMIN_PASSWORD.encode()):
            throttle_clear(key)
            session["admin_until"] = time.time() + ADMIN_WINDOW
            return None
        else:
            throttle_fail(key)
            msg = "Wrong PIN."
    if wants_json():
        # API / fetch callers must get JSON - a PIN form in an AJAX response is a parse error.
        return jsonify(ok=False, error=msg, code="ADMIN_REQUIRED"), 401
    back = request.full_path.rstrip("?")          # keep ?from=...&to=... and friends
    return render_template("admin_pin.html", form=list(request.form.items(multi=True)), pin_error=sent and msg,
                           back=back, admin_window=ADMIN_WINDOW), 401


def actor():
    """Who the audit trail blames - 'name+PIN' when a cashier used the manager PIN."""
    user = current_user()
    if user is None:
        return "anonymous"
    if user["role"] != "admin" and is_admin():
        return user["username"] + "+PIN"
    return user["username"]


# ------------------------------------------------------------ account management
def new_user_error(username, password, role):
    if not USERNAME_RE.match(username or ""):
        return ("Username must be 3-32 characters: lowercase letters, digits, "
                "dot, dash or underscore, starting with a letter or digit.")
    if len(password) < MIN_PASSWORD_LEN:
        return f"Password needs at least {MIN_PASSWORD_LEN} characters."
    if role not in ROLES:
        return "Unknown role."
    return None


def is_last_active_admin(uid):
    row = db().execute("SELECT role, active FROM users WHERE id = ?", (uid,)).fetchone()
    if row is None or row["role"] != "admin" or not row["active"]:
        return False
    others = db().execute("SELECT COUNT(*) AS n FROM users"
                          " WHERE role = 'admin' AND active = 1 AND id <> ?", (uid,)).fetchone()
    return others["n"] == 0


@app.route("/accounts")
def accounts():
    rows = db().execute("SELECT id, username, role, active, created_at, last_login"
                        " FROM users ORDER BY role DESC, username").fetchall()
    return render_template("accounts.html", users=rows, roles=ROLES,
                           min_len=MIN_PASSWORD_LEN)


@app.route("/accounts/new", methods=["POST"])
def account_new():
    username = (request.form.get("username") or "").strip().lower()
    password = request.form.get("password") or ""
    role = (request.form.get("role") or "cashier").strip()
    err = new_user_error(username, password, role)
    if err:
        flash(err, "error")
        return redirect(url_for("accounts"))
    try:
        db().execute("INSERT INTO users (username, pass_hash, role, created_at) VALUES (?, ?, ?, ?)",
                     (username, generate_password_hash(password), role, now_local()))
        db().commit()
        flash(f"Account {username} created as {role}.", "ok")
    except sqlite3.IntegrityError:
        db().rollback()
        flash("That username already exists.", "error")
    return redirect(url_for("accounts"))


@app.route("/accounts/<int:uid>", methods=["POST"])
def account_update(uid):
    user = db().execute("SELECT id, username, role, active FROM users WHERE id = ?",
                        (uid,)).fetchone()
    if user is None:
        flash("Account not found.", "error")
        return redirect(url_for("accounts"))
    role = (request.form.get("role") or user["role"]).strip()
    password = request.form.get("password") or ""
    if role not in ROLES:
        flash("Unknown role.", "error")
        return redirect(url_for("accounts"))
    demoting = user["role"] == "admin" and (role != "admin" or not user["active"])
    if demoting and is_last_active_admin(uid):
        flash("Cannot demote the last active admin.", "error")
        return redirect(url_for("accounts"))
    if role != user["role"]:
        db().execute("UPDATE users SET role = ? WHERE id = ?", (role, uid))
        session.pop("admin_until", None)     # a role change re-decides the current session
    if password:
        if len(password) < MIN_PASSWORD_LEN:
            db().rollback()
            flash(f"Password needs at least {MIN_PASSWORD_LEN} characters.", "error")
            return redirect(url_for("accounts"))
        db().execute("UPDATE users SET pass_hash = ? WHERE id = ?",
                     (generate_password_hash(password), uid))
        if uid == session.get("uid"):
            flash("Your password was changed.", "ok")
    db().commit()
    flash(f"Account {user['username']} updated.", "ok")
    return redirect(url_for("accounts"))


@app.route("/accounts/<int:uid>/toggle", methods=["POST"])
def account_toggle(uid):
    user = db().execute("SELECT id, username, role, active FROM users WHERE id = ?",
                        (uid,)).fetchone()
    if user is None:
        flash("Account not found.", "error")
        return redirect(url_for("accounts"))
    if user["active"] and is_last_active_admin(uid):
        flash("Cannot disable the last active admin.", "error")
        return redirect(url_for("accounts"))
    db().execute("UPDATE users SET active = ? WHERE id = ?", (0 if user["active"] else 1, uid))
    db().commit()
    if uid == session.get("uid") and user["active"]:
        return redirect(url_for("logout"))   # switched myself off
    flash(f"Account {user['username']} " + ("disabled." if user["active"] else "enabled."), "ok")
    return redirect(url_for("accounts"))


@app.route("/accounts/<int:uid>/delete", methods=["POST"])
def account_delete(uid):
    user = db().execute("SELECT id, username, role, active FROM users WHERE id = ?",
                        (uid,)).fetchone()
    if user is None:
        flash("Account not found.", "error")
        return redirect(url_for("accounts"))
    if uid == session.get("uid"):
        flash("You cannot delete your own account - disable it instead.", "error")
        return redirect(url_for("accounts"))
    if user["role"] == "admin" and user["active"] and is_last_active_admin(uid):
        flash("Cannot delete the last active admin.", "error")
        return redirect(url_for("accounts"))
    db().execute("DELETE FROM users WHERE id = ?", (uid,))
    db().commit()
    flash(f"Account {user['username']} deleted.", "ok")
    return redirect(url_for("accounts"))


@app.route("/logs")
def logs():
    """Admin-only audit trail: every stock move - who did it, what changed, why."""
    q = (request.args.get("q") or "").strip()
    sql = ("SELECT l.id, l.created_at, l.actor, l.reason, l.old_qty, l.new_qty, l.delta,"
           " COALESCE(p.name, '(deleted product)') AS name, l.sale_id, l.loan_id"
           " FROM inventory_logs l LEFT JOIN products p ON p.id = l.product_id")
    args: list = []
    if q:
        # product names through their casefolded column: LIKE alone is case-blind only for a-z
        sql += " WHERE p.n_search LIKE ? ESCAPE '\\' OR l.actor LIKE ? OR l.reason LIKE ?"
        args = [like_terms(q), f"%{q}%", f"%{q}%"]
    sql += " ORDER BY l.id DESC LIMIT 300"
    rows = db().execute(sql, args).fetchall()
    return render_template("logs.html", rows=rows, q=q)


@app.context_processor
def security_globals():
    from markupsafe import Markup
    return {"csrf_token": session.get("csrf", ""),
            "csrf_field": Markup('<input type="hidden" name="csrf" value="'
                                   + session.get("csrf", "") + '">'),
            "is_admin": is_admin(),
            "me": current_user(),
            "trial": trial_left(),
            "ADMIN_ON": bool(ADMIN_PASSWORD),
            "LANG": lang()}

app.jinja_env.globals["CURRENCY"] = CURRENCY
app.jinja_env.globals["VAT_PERCENT"] = VAT_PERCENT
app.jinja_env.filters["money"] = money


@lru_cache(maxsize=32)
def content_hash(path, _mtime, _size):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


def asset_v(filename):
    """Cache-buster taken from the file's content. Its date would not do: Vercel gives every
    file the same one (2018), so the address never changed between versions."""
    path = BASE / "static" / filename
    try:
        st = path.stat()
        return content_hash(str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return 0


app.jinja_env.globals["asset_v"] = asset_v

# Bump this whenever SCHEMA/migrations below change - it is what lets a hosted
# database skip the whole migration crawl on boot (6.7s of round trips -> 2).
SCHEMA_VERSION = "13"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT UNIQUE,
    name TEXT NOT NULL,
    cost INTEGER NOT NULL DEFAULT 0,
    price INTEGER NOT NULL DEFAULT 0,
    qty INTEGER NOT NULL DEFAULT 0,
    low_stock_at INTEGER NOT NULL DEFAULT 5,
    n_search TEXT NOT NULL DEFAULT '',
    n_sku TEXT NOT NULL DEFAULT '',
    n_barcode TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL UNIQUE,
    total INTEGER NOT NULL,
    paid INTEGER NOT NULL DEFAULT 0,
    change INTEGER NOT NULL DEFAULT 0,
    item_count INTEGER NOT NULL,
    customer_phone TEXT,
    customer_note TEXT,
    n_search TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    method TEXT NOT NULL,
    amount INTEGER NOT NULL,
    note TEXT,
    n_note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sale_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    price INTEGER NOT NULL,
    qty INTEGER NOT NULL,
    line_total INTEGER NOT NULL,
    n_name TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS payment_methods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    commission_percent REAL NOT NULL DEFAULT 0,
    commission_mode TEXT NOT NULL DEFAULT 'ABSORBED'
        CHECK (commission_mode IN ('ABSORBED','SURCHARGE')),
    active INTEGER NOT NULL DEFAULT 1,
    sort INTEGER NOT NULL DEFAULT 0,
    requires_note INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS held_carts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    label TEXT,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT,
    price INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS set_products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id INTEGER NOT NULL REFERENCES sets(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    qty INTEGER NOT NULL DEFAULT 1,
    UNIQUE (set_id, product_id)
);
/* FK columns - every one of these is a separate Turso round trip per sale page,
   receipt and set breakdown, so they must not be full scans. */
CREATE INDEX IF NOT EXISTS idx_sale_items_sale ON sale_items(sale_id);
CREATE INDEX IF NOT EXISTS idx_sale_items_product ON sale_items(product_id);
CREATE INDEX IF NOT EXISTS idx_payments_sale ON payments(sale_id);
CREATE INDEX IF NOT EXISTS idx_set_products_set ON set_products(set_id);
CREATE TABLE IF NOT EXISTS inventory_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    old_qty INTEGER,
    new_qty INTEGER,
    delta INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    actor TEXT,
    sale_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS login_throttle (
    key TEXT PRIMARY KEY,
    fails INTEGER NOT NULL DEFAULT 0,
    started REAL NOT NULL DEFAULT 0,
    locked REAL NOT NULL DEFAULT 0
);
/* A refund hands money back for some (or all) of a sale's lines. The sale itself is
   never edited except for its running refunded total, so the receipt stays the truth. */
CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    amount INTEGER NOT NULL,
    method TEXT NOT NULL,
    restocked INTEGER NOT NULL DEFAULT 1,
    reason TEXT,
    actor TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS refund_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    refund_id INTEGER NOT NULL REFERENCES refunds(id) ON DELETE CASCADE,
    sale_item_id INTEGER NOT NULL REFERENCES sale_items(id) ON DELETE CASCADE,
    qty INTEGER NOT NULL,
    amount INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refunds_sale ON refunds(sale_id);
CREATE INDEX IF NOT EXISTS idx_refund_items_line ON refund_items(sale_item_id);
/* One permanent row: a stock guard that fails inserts id 1 a second time and
   aborts the whole checkout transaction instead of going negative. */
CREATE TABLE IF NOT EXISTS stock_guards (id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- what the warranty card says per line: serial typed at the counter, months if changed
-- line_key: "i<sale_item_id>" for a product line, "i<sale_item_id>-p<product_id>" for a set part
CREATE TABLE IF NOT EXISTS warranty_lines (
    sale_id INTEGER NOT NULL,
    line_key TEXT NOT NULL,
    serial TEXT,
    n_serial TEXT NOT NULL DEFAULT '',
    months INTEGER,
    PRIMARY KEY (sale_id, line_key)
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    pass_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin','cashier')),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    last_login TEXT
);
CREATE INDEX IF NOT EXISTS idx_users_username ON users (username);
CREATE INDEX IF NOT EXISTS idx_inv_logs_product ON inventory_logs(product_id);
CREATE INDEX IF NOT EXISTS idx_inv_logs_created ON inventory_logs(created_at);
/* Internal loans: goods handed to the shop's own stalls on credit. Stock leaves at
   handover, but nothing is a sale until the stall has paid in full - then the loan
   turns into one ordinary sale dated on the payoff day (loans.sale_id). */
CREATE TABLE IF NOT EXISTS stalls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    contact TEXT,
    note TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL UNIQUE,
    stall_id INTEGER NOT NULL REFERENCES stalls(id),
    total INTEGER NOT NULL,
    repaid INTEGER NOT NULL DEFAULT 0,
    returned_amount INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','paid','cancelled')),
    due_date TEXT,
    note TEXT,
    sale_id INTEGER REFERENCES sales(id) ON DELETE SET NULL,
    actor TEXT,
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS loan_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id INTEGER NOT NULL REFERENCES loans(id) ON DELETE CASCADE,
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    set_id INTEGER REFERENCES sets(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    retail INTEGER NOT NULL,
    price INTEGER NOT NULL,
    qty INTEGER NOT NULL,
    returned_qty INTEGER NOT NULL DEFAULT 0,
    line_total INTEGER NOT NULL,
    n_name TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS loan_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id INTEGER NOT NULL REFERENCES loans(id) ON DELETE CASCADE,
    method TEXT NOT NULL,
    amount INTEGER NOT NULL,
    paid_on TEXT NOT NULL,
    note TEXT,
    actor TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS loan_returns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id INTEGER NOT NULL REFERENCES loans(id) ON DELETE CASCADE,
    loan_item_id INTEGER NOT NULL REFERENCES loan_items(id) ON DELETE CASCADE,
    qty INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    actor TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loans_stall ON loans(stall_id);
CREATE INDEX IF NOT EXISTS idx_loans_status ON loans(status, id);
CREATE INDEX IF NOT EXISTS idx_loan_items_loan ON loan_items(loan_id);
CREATE INDEX IF NOT EXISTS idx_loan_payments_loan ON loan_payments(loan_id);
CREATE INDEX IF NOT EXISTS idx_loan_returns_loan ON loan_returns(loan_id);
/* One row per recorded sale or loan, keyed by the till session's one-time token. The
   same request arriving twice (a retry, two tabs) hits the primary key and records nothing. */
CREATE TABLE IF NOT EXISTS submit_tokens (
    token TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    ref_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""

PRODUCT_COLUMNS = [
    ("barcode", "TEXT"),
    ("brand", "TEXT"),
    ("model", "TEXT"),
    ("specifications", "TEXT"),
    ("category_id", "INTEGER REFERENCES categories(id) ON DELETE SET NULL"),
    ("supplier_id", "INTEGER REFERENCES suppliers(id) ON DELETE SET NULL"),
    ("active", "INTEGER NOT NULL DEFAULT 1"),
    ("n_search", "TEXT NOT NULL DEFAULT ''"),
    ("n_sku", "TEXT NOT NULL DEFAULT ''"),
    ("n_barcode", "TEXT NOT NULL DEFAULT ''"),
    ("warranty_months", "INTEGER"),          # NULL = use the category's
]
CATEGORY_COLUMNS = [
    ("warranty_months", "INTEGER"),          # NULL = use the shop default
]
PAYMENT_COLUMNS = [
    ("commission_percent", "REAL NOT NULL DEFAULT 0"),
    ("commission_mode", "TEXT"),
    ("commission_amount", "INTEGER NOT NULL DEFAULT 0"),
    ("note", "TEXT"),
    ("n_note", "TEXT NOT NULL DEFAULT ''"),
]
SALE_COLUMNS = [
    ("vat_amount", "INTEGER NOT NULL DEFAULT 0"),
    ("discount", "INTEGER NOT NULL DEFAULT 0"),      # sum of the line discounts
    ("customer_phone", "TEXT"),
    ("customer_note", "TEXT"),
    ("paid", "INTEGER NOT NULL DEFAULT 0"),
    ("change", "INTEGER NOT NULL DEFAULT 0"),
    ("n_search", "TEXT NOT NULL DEFAULT ''"),
    ("voided_at", "TEXT"),
    ("voided_by", "TEXT"),
    ("refunded", "INTEGER NOT NULL DEFAULT 0"),
]
SALE_ITEM_COLUMNS = [
    ("set_id", "INTEGER REFERENCES sets(id) ON DELETE SET NULL"),
    ("n_name", "TEXT NOT NULL DEFAULT ''"),
    ("discount", "INTEGER NOT NULL DEFAULT 0"),   # money off this line; line_total is after it
]
PAYMENT_SEED = [
    ("cash", "Cash", 0, "ABSORBED", 1, 10, 0),
    ("card", "Credit card", 0, "ABSORBED", 1, 20, 0),
    ("bank", "Bank transfer", 0, "ABSORBED", 1, 30, 0),
    ("mobile", "Mobile wallet", 0, "ABSORBED", 1, 40, 0),
    ("leasing", "Leasing", 0, "ABSORBED", 1, 50, 1),
]
# methods that need a note typed in (which leasing app / provider the client used)
NOTE_REQUIRED_KEYS = {"leasing"}


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


class Row:
    """sqlite3.Row lookalike - dict-style rows from local SQLite and Turso alike."""
    __slots__ = ("_at", "_vals")

    def __init__(self, at, vals):
        self._at = at                # {column name: position}, shared by every row of a result
        self._vals = tuple(vals)

    def keys(self):
        return list(self._at)

    def items(self):
        return [(name, self._vals[i]) for name, i in self._at.items()]

    def __getitem__(self, key):
        return self._vals[key if isinstance(key, int) else self._at[key]]

    def __contains__(self, key):
        return key in self._at if isinstance(key, str) else key in self._vals

    def __iter__(self):
        return iter(self._vals)

    def __len__(self):
        return len(self._vals)

    def __repr__(self):
        return repr(self._vals)


class Result:
    """One cursor face for both sqlite3 and libsql."""

    def __init__(self, cur):
        self.lastrowid = cur.lastrowid
        self.rowcount = cur.rowcount
        self._at = {}
        for i, d in enumerate(cur.description or ()):
            # libsql reports some column names uppercased (key -> KEY); the app speaks lowercase.
            self._at.setdefault(str(d[0] or "").lower(), i)
        self._rows = cur.fetchall() if cur.description else []

    def fetchall(self):
        return [Row(self._at, r) for r in self._rows]

    def fetchone(self):
        return Row(self._at, self._rows[0]) if self._rows else None

    def fetchmany(self, size=None):
        take = len(self._rows) if size is None else size
        out = [Row(self._at, r) for r in self._rows[:take]]
        self._rows = self._rows[take:]
        return out

    def __iter__(self):
        return iter(self.fetchall())


def as_sqlite_error(exc):
    """libsql reports constraint clashes as plain ValueError; keep one exception face."""
    msg = str(exc)
    if "SQLITE_CONSTRAINT" in msg or "UNIQUE constraint" in msg or "FOREIGN KEY" in msg:
        return sqlite3.IntegrityError(msg)
    return exc


SAFE_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def ident(name):
    """Table / column name veto - identifiers can't be bound as parameters, so any
    SQL built from a dynamic name has to pass here first."""
    name = str(name)
    if not SAFE_IDENT.match(name):
        raise ValueError(f"refusing unsafe SQL identifier: {name!r}")
    return name


LOG_SQL = """INSERT INTO inventory_logs (product_id, old_qty, new_qty, delta, reason, actor, sale_id,
                                        created_at)
             SELECT id, qty, qty + ?, ?, ?, ?, ?, ? FROM products WHERE id = ?"""


def log_params(pid, delta, reason, sale_id=None, who=None):
    return (delta, delta, reason, who or actor(), sale_id, now_local(), pid)


def stock_moves(moves, reason, who, stamp, sale_id=None, loan_id=None):
    """Statements that change the stock of any number of products, {product_id: +/-qty}: one log
    line each, then the quantities. Two trips to the database, not two per product."""
    if not moves:
        return []
    flat = [v for pid, delta in moves.items() for v in (pid, delta)]
    moved = "WITH d(pid, n) AS (VALUES " + ", ".join("(?, ?)" for _ in moves) + ") "
    return [(moved + """INSERT INTO inventory_logs (product_id, old_qty, new_qty, delta, reason, actor, sale_id,
                                                    loan_id, created_at)
                        SELECT p.id, p.qty, p.qty + d.n, d.n, ?, ?, ?, ?, ? FROM d JOIN products p ON p.id = d.pid""",
             flat + [reason, who, sale_id, loan_id, stamp]),
            (moved + """UPDATE products SET qty = qty + (SELECT n FROM d WHERE d.pid = products.id)
                        WHERE id IN (SELECT pid FROM d)""", flat)]


def insert_parts(sql):
    """'INSERT .. VALUES (?, ?) ..' -> (head, '(?, ?)', tail), or None when it is not that shape."""
    m = re.match(r"\s*INSERT\b.*?\bVALUES\s*(?=\()", sql, re.S | re.I)
    if not m:
        return None
    depth = 0
    for i in range(m.end(), len(sql)):
        depth += {"(": 1, ")": -1}.get(sql[i], 0)
        if not depth:
            return sql[:m.end()], sql[m.end():i + 1], sql[i + 1:]
    return None


def chunks(rows, size):
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


class DB:
    """Thin adapter so a single code path serves local SQLite and hosted Turso."""

    def __init__(self, conn):
        self._c = conn
        self._fk = False             # foreign keys not switched on yet, see execute()

    def _guard(self, fn, *args):
        try:
            return fn(*args)
        except sqlite3.Error:
            raise
        except Exception as exc:
            raise as_sqlite_error(exc) from exc

    def _before(self, sql):
        """SQLite ignores REFERENCES ... ON DELETE unless foreign keys are switched on, per
        connection. Only writes need it, and on Turso it is a trip of its own, so it waits for
        the first one - which is never inside a transaction yet, where it would do nothing."""
        word = sql.lstrip()[:20].upper()
        if word.startswith("PRAGMA FOREIGN_KEYS"):
            self._fk = True          # the caller decides from here on (see migrate_money_to_integer)
        elif not self._fk and not word.startswith(("SELECT", "PRAGMA")):
            self._fk = True
            try:
                self._c.execute("PRAGMA foreign_keys = ON")
            except Exception as exc:                  # a backend without the pragma
                app.logger.warning("could not enable foreign keys: %s", exc)

    def execute(self, sql, args=()):
        self._before(sql)
        return Result(self._guard(self._c.execute, sql, tuple(args)))

    def executemany(self, sql, seq):
        """Plain INSERT ... VALUES rows travel together, up to 200 at a time: libsql sends every
        row of its own executemany separately, so 1,000 products would be 1,000 trips."""
        self._before(sql)
        seq = [tuple(x) for x in seq]
        parts = insert_parts(sql) if len(seq) > 1 else None
        if parts is None:
            return Result(self._guard(self._c.executemany, sql, seq))
        head, group, tail = parts
        for some in chunks(seq, 200):
            self._guard(self._c.execute, head + ", ".join([group] * len(some)) + tail,
                        tuple(v for row in some for v in row))

    def executescript(self, sql):
        self._before(sql)
        self._guard(self._c.executescript, sql)

    def script(self, statements):
        """One transaction: the whole checkout travels together.

        A statement is plain SQL or a (sql, params) pair - and when params is a list
        of pairs it becomes one executemany, so a 12-line cart is a handful of round
        trips instead of a hundred. Values are bound, never formatted into SQL.

        A failing statement (a stock guard, a unique clash) aborts every statement
        in the script, so no half-written sale can survive.
        """
        nested = bool(getattr(self._c, "in_transaction", False))
        if not nested:
            self.execute("BEGIN IMMEDIATE")
        try:
            for st in statements:
                if isinstance(st, tuple):
                    sql, params = st
                    if isinstance(params, list) and not params:
                        continue                      # no rows: nothing to send
                    batch = isinstance(params, list) and all(isinstance(p, tuple) for p in params)
                    self.executemany(sql, params) if batch else self.execute(sql, tuple(params))
                else:
                    self.execute(st)
        except Exception:
            if not nested:
                self.rollback()
            raise
        if not nested:
            self.commit()

    def commit(self):
        self._guard(self._c.commit)

    def rollback(self):
        self._guard(self._c.rollback)

    def close(self):
        try:
            self._c.close()
        except Exception:
            pass


def connect():
    if TURSO_URL:
        import libsql
        conn = DB(libsql.connect(TURSO_URL, auth_token=TURSO_TOKEN))
    else:
        raw = sqlite3.connect(DB_PATH)
        raw.row_factory = sqlite3.Row
        conn = DB(raw)
    return conn


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


# ---------------------------------------------- search plumbing
def norm(value):
    return str(value if value is not None else "").casefold()


def query_words(raw):
    """'rtx 5060' -> ['rtx', '5060'] - each word must match somewhere."""
    return [w for w in re.split(r"\s+", (raw or "").strip()) if w]


def like_terms(text):
    """%word% with the user's own % and _ escaped so they stay literal."""
    escaped = norm(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def match_any(columns, value):
    """(col LIKE ? OR ...) for one word across already casefolded search columns.

    The folds live in the rows (n_search / n_note / n_name) rather than in a
    SQLite UDF, because Turso/libsql cannot register Python functions and its
    own lower() leaves Cyrillic untouched.
    """
    clause = " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in columns)
    like = like_terms(value)
    return f"({clause})", [like] * len(columns)


def all_words(columns, raw):
    """Every typed word must match at least one column. Returns (clause, args)."""
    clauses, args = [], []
    for word in query_words(raw):
        clause, extra = match_any(columns, word)
        clauses.append(clause)
        args += extra
    return (" AND ".join(clauses), args)


def product_columns():
    return ["p.n_search"]


def blob_of(*parts):
    """Casefolded haystack built from the searchable text of one row."""
    return norm(" ".join(str(p if p is not None else "") for p in parts))


def product_stamp(sku, name, barcode, brand):
    return (blob_of(name, sku, barcode, brand), norm(sku), norm(barcode))


def add_columns(conn, table, columns):
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({ident(table)})")}
    for name, decl in columns:
        if name not in have:
            conn.execute(f"ALTER TABLE {ident(table)} ADD COLUMN {ident(name)} {decl}")


def backfill_search(conn):
    """Fill the casefolded search columns for rows written before they existed.

    Python casefolds Cyrillic correctly; SQLite lower() (and libsql's) does not,
    which is why the fold has to happen here in Python and not in SQL.
    """
    for r in conn.execute("SELECT id, sku, name, barcode, brand FROM products"
                          " WHERE n_search IS NULL OR n_search = ''").fetchall():
        blob, n_sku, n_barcode = product_stamp(r["sku"], r["name"], r["barcode"], r["brand"])
        conn.execute("UPDATE products SET n_search=?, n_sku=?, n_barcode=? WHERE id=?",
                     (blob, n_sku, n_barcode, r["id"]))
    for r in conn.execute("SELECT id, ref, customer_phone, customer_note FROM sales"
                          " WHERE n_search IS NULL OR n_search = ''").fetchall():
        conn.execute("UPDATE sales SET n_search=? WHERE id=?",
                     (blob_of(r["ref"], r["customer_phone"], r["customer_note"]), r["id"]))
    for r in conn.execute("SELECT id, name FROM sale_items"
                          " WHERE n_name IS NULL OR n_name = ''").fetchall():
        conn.execute("UPDATE sale_items SET n_name=? WHERE id=?", (norm(r["name"]), r["id"]))
    for r in conn.execute("SELECT id, note FROM payments"
                          " WHERE n_note IS NULL OR n_note = ''").fetchall():
        conn.execute("UPDATE payments SET n_note=? WHERE id=?", (norm(r["note"]), r["id"]))


MONEY_COLUMNS = {
    "products": ("cost", "price"),
    "sets": ("price",),
    "sales": ("total", "paid", "change", "vat_amount"),
    "sale_items": ("price", "line_total"),
    "payments": ("amount", "commission_amount"),
}


def money_tables_left(conn):
    """Tables whose money columns are still declared REAL (built before schema 9)."""
    left = []
    for table, cols in MONEY_COLUMNS.items():
        types = {r[1]: (r[2] or "").upper() for r in conn.execute(f"PRAGMA table_info({ident(table)})")}
        if any(types.get(c) == "REAL" for c in cols):
            left.append(table)
    return left


def migrate_money_to_integer(conn):
    """Rebuild every money table so amounts are INTEGER (whole tögrög).

    A REAL column turns even 1900000 into 1900000.0, so changing the declared type is
    the only real fix, and SQLite can only do that by copying the table. Foreign keys
    must be OFF while a parent table is dropped, or the drop would cascade-delete its
    children - so if the backend will not switch them off, nothing is touched.
    Returns True when every money column is INTEGER afterwards."""
    left = money_tables_left(conn)
    if not left:
        return True
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        app.logger.error("money migration skipped: foreign keys could not be switched off")
        conn.execute("PRAGMA foreign_keys = ON")
        return False
    try:
        conn.execute("BEGIN")
        for table in left:
            cols = MONEY_COLUMNS[table]
            create = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                                  (table,)).fetchone()[0]
            indexes = [r[0] for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
                (table,)).fetchall()]
            new = f"{table}__int"
            sql = re.sub(r"^CREATE TABLE (IF NOT EXISTS )?\"?\w+\"?", f"CREATE TABLE {new}", create.strip())
            for c in cols:
                sql = re.sub(rf"(\b{c}\b\s+)REAL\b", r"\1INTEGER", sql)
            conn.execute(f"DROP TABLE IF EXISTS {new}")
            conn.execute(sql)
            names = [r[1] for r in conn.execute(f"PRAGMA table_info({ident(table)})")]
            pick = ", ".join(f"CAST(ROUND({ident(n)}) AS INTEGER)" if n in cols else ident(n)
                             for n in names)
            conn.execute(f"INSERT INTO {new} ({', '.join(ident(n) for n in names)}) "
                         f"SELECT {pick} FROM {ident(table)}")
            before = conn.execute(f"SELECT COUNT(*) FROM {ident(table)}").fetchone()[0]
            after = conn.execute(f"SELECT COUNT(*) FROM {new}").fetchone()[0]
            if before != after:
                raise RuntimeError(f"{table}: copied {after} of {before} rows")
            conn.execute(f"DROP TABLE {ident(table)}")
            conn.execute(f"ALTER TABLE {new} RENAME TO {ident(table)}")
            for ix in indexes:
                conn.execute(ix)
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise RuntimeError(f"foreign key check failed after money migration: {broken[:3]}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    return not money_tables_left(conn)


def init_db(conn=None):
    """Create/upgrade the schema on Turso (or on any connection you hand it)."""
    own = conn is None
    conn = conn or connect()
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    marker = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if marker is None:
        start_trial(conn)
    if marker is not None and marker["value"] == SCHEMA_VERSION:
        seed_users(conn)             # cheap SELECT; re-seeds if the table is somehow empty
        conn.commit()
        if own:
            conn.close()
        return                       # already built: 4 round trips instead of ~30
    conn.executescript(SCHEMA)
    conn.execute("INSERT OR IGNORE INTO stock_guards (id) VALUES (1)")
    add_columns(conn, "products", PRODUCT_COLUMNS)
    add_columns(conn, "categories", CATEGORY_COLUMNS)
    add_columns(conn, "payments", PAYMENT_COLUMNS)
    add_columns(conn, "sale_items", SALE_ITEM_COLUMNS)
    add_columns(conn, "inventory_logs", [("loan_id", "INTEGER")])

    # These need columns that ALTER TABLE added, so they come after add_columns.
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_products_active_name ON products(active, name);
        CREATE INDEX IF NOT EXISTS idx_products_category ON products(category_id);
        CREATE INDEX IF NOT EXISTS idx_sets_active ON sets(active, name);
        CREATE INDEX IF NOT EXISTS idx_inv_logs_loan ON inventory_logs(loan_id);
    """)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(sales)").fetchall()}
    add_columns(conn, "sales", SALE_COLUMNS)
    if "paid" not in cols or "change" not in cols:
        conn.execute("UPDATE sales SET paid = total WHERE paid = 0")

    add_columns(conn, "payment_methods",
                [("requires_note", "INTEGER NOT NULL DEFAULT 0")])
    conn.executemany(
        "INSERT OR IGNORE INTO payment_methods"
        " (key, label, commission_percent, commission_mode, active, sort, requires_note)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)", PAYMENT_SEED)
    keys = ",".join(f"'{k}'" for k in sorted(NOTE_REQUIRED_KEYS))
    conn.execute(f"UPDATE payment_methods SET requires_note = 1"
                 f" WHERE key IN ({keys}) AND requires_note <> 1")
    conn.execute(f"UPDATE payment_methods SET requires_note = 0"
                 f" WHERE key NOT IN ({keys}) AND requires_note <> 0")
    seed_users(conn)
    backfill_search(conn)
    # shifts were never used; drop the table only while it is still empty
    has_shifts = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'shifts'").fetchone()
    if has_shifts and not conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]:
        conn.execute("DROP TABLE shifts")
    conn.commit()
    if not migrate_money_to_integer(conn):
        # leave the version unset so the next boot tries again; REAL still works meanwhile
        if own:
            conn.close()
        return
    conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)"
                 " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (SCHEMA_VERSION,))
    conn.commit()
    if own:
        conn.close()


def payment_rows(active_only=False):
    rows = g.get("payment_rows")                  # one round trip per request, not five
    if rows is None:
        rows = g.payment_rows = db().execute("SELECT * FROM payment_methods ORDER BY sort, id").fetchall()
    return [r for r in rows if r["active"]] if active_only else rows


def payment_map():
    return {r["key"]: dict(r) for r in payment_rows()}


def surcharge_of(pm, amount):
    if pm is None or not pm.get("commission_percent"):
        return 0
    if pm.get("commission_mode") != "SURCHARGE":
        return 0
    return whole(amount * pm["commission_percent"] / 100.0)


def absorbed_of(pm, amount):
    if pm is None or not pm.get("commission_percent"):
        return 0
    if pm.get("commission_mode") != "ABSORBED":
        return 0
    return whole(amount * pm["commission_percent"] / 100.0)


def vat_of(goods_total):
    if not session.get("vat"):
        return 0
    return whole(goods_total * VAT_PERCENT / 100.0)


def surcharge_total(pays):
    """Fees the customer pays on top for SURCHARGE methods (e.g. card +2%)."""
    pm = payment_map()
    return whole(sum(surcharge_of(pm.get(p["method"]), p["amount"]) for p in pays))


def pay_totals(conn, pays, goods_total):
    """A surcharge rides on its payment line: the line's amount covers goods + VAT,
    the fee is charged on top. So it is added to both the total and what was paid,
    and the balance (what is still owed for the goods) does not move."""
    vat = vat_of(goods_total)
    fee = surcharge_total(pays)
    total = whole(goods_total + vat + fee)
    paid = whole(sum(p["amount"] for p in pays) + fee)
    return total, paid, vat


def category_rows():
    """Once per request - several views in the same request want the same chips."""
    cached = getattr(g, "_category_rows", None)
    if cached is None:
        cached = db().execute("""SELECT c.*, COUNT(p.id) AS product_count FROM categories c
                                LEFT JOIN products p ON p.category_id = c.id AND p.active = 1
                                GROUP BY c.id ORDER BY c.name""").fetchall()
        g._category_rows = cached
    return cached


def supplier_rows():
    cached = getattr(g, "_supplier_rows", None)
    if cached is None:
        cached = db().execute("""SELECT s.*, COUNT(p.id) AS product_count FROM suppliers s
                                LEFT JOIN products p ON p.supplier_id = s.id AND p.active = 1
                                GROUP BY s.id ORDER BY s.name""").fetchall()
        g._supplier_rows = cached
    return cached


def to_int(value):
    """A whole number the database can hold, or None."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if abs(n) < 2 ** 63 else None


# ---------------------------------------------------------------- inventory
SORT_COLUMNS = {
    "name": ("p.name", True),
    "category": ("c.name", True),
    "brand": ("p.brand", True),
    "cost": ("p.cost", False),
    "retail": ("p.price", False),
    "stock": ("p.qty", False),
    "supplier": ("s.name", True),
}


def sort_args():
    sort = (request.args.get("sort") or "name").strip().lower()
    if sort not in SORT_COLUMNS:
        sort = "name"
    sdir = "desc" if (request.args.get("sdir") or "asc").strip().lower() == "desc" else "asc"
    return sort, sdir


def order_by(sort, sdir):
    col, is_text = SORT_COLUMNS[sort]
    if is_text:
        expr = f"IFNULL({col}, '') COLLATE NOCASE"
    else:
        expr = f"IFNULL({col}, 0)"
    return f"ORDER BY {expr} {sdir.upper()}, p.id"


INV_PAGE = 200        # rows sent at a time; 3,000 products in one page were 2.8 MB, and Vercel stops at 4.5


def product_rows(q, cat_id, low, sort, sdir, offset=None):
    """Active products matching the inventory filter bar, in the requested order: (rows, how many
    match, how many of those are low). offset=None reads them all, else one piece of INV_PAGE."""
    d = db()
    where = "p.active = 1"
    args = []
    if q:
        clause, extra = all_words(product_columns(), q)
        if clause:
            where += f" AND {clause}"
            args += extra
    if cat_id is not None:
        extra_sql, extra = category_filter(cat_id)
        where += extra_sql
        args += extra
    if low in ("1", "on", "yes"):
        where += " AND p.qty <= p.low_stock_at"

    sql = """SELECT p.*, c.name AS category, s.name AS supplier
             FROM products p
             LEFT JOIN categories c ON c.id = p.category_id
             LEFT JOIN suppliers s ON s.id = p.supplier_id
             WHERE """ + where + " " + order_by(sort, sdir)
    if offset is None:
        rows = [dict(r) for r in d.execute(sql, args).fetchall()]
        return rows, len(rows), sum(1 for r in rows if r["qty"] <= r["low_stock_at"])
    n = d.execute("SELECT COUNT(*), COALESCE(SUM(p.qty <= p.low_stock_at), 0) FROM products p WHERE " + where,
                  args).fetchone()
    rows = [dict(r) for r in d.execute(sql + " LIMIT ? OFFSET ?", args + [INV_PAGE, offset]).fetchall()]
    return rows, n[0], n[1]


@app.route("/inventory")
def inventory():
    d = db()
    tab = (request.args.get("tab") or "products").lower()
    sort, sdir = sort_args()
    categories = category_rows()

    if tab == "sets":
        rows = set_catalog(need={})          # stock as it stands, ignoring this till's cart
        for s in rows:
            s["can_sell"] = 0 if not s["components"] else s["available"]
        return render_template("inventory.html", tab="sets", sets=rows, sort=sort, sdir=sdir)

    if tab == "categories":
        return render_template("inventory.html", tab=tab, categories=categories, sort=sort, sdir=sdir,
                               shop_default_months=shop()["warranty_default"])

    if tab == "deleted":
        rows = [dict(r) for r in d.execute("""SELECT p.*, c.name AS category, s.name AS supplier
                                             FROM products p
                                             LEFT JOIN categories c ON c.id = p.category_id
                                             LEFT JOIN suppliers s ON s.id = p.supplier_id
                                             WHERE p.active = 0 """ + order_by(sort, sdir)).fetchall()]
        return render_template("inventory.html", tab=tab, products=rows, categories=categories,
                               sort=sort, sdir=sdir)

    q = request.args.get("q", "").strip()
    cat_id = to_int(request.args.get("cat"))
    low = request.args.get("low", "")
    rows, count, low_count = product_rows(q, cat_id, low, sort, sdir, offset=0)
    low_total = low_count                # the same number, unless the list is filtered
    if q or cat_id is not None:
        low_total = d.execute("SELECT COUNT(*) FROM products WHERE active = 1 AND qty <= low_stock_at").fetchone()[0]

    return render_template("inventory.html", tab="products", products=rows, q=q, count=count,
                           cat_id=cat_id, low=low, low_count=low_count, low_total=low_total,
                           categories=categories, sort=sort, sdir=sdir)


def on_loan_qty(conn):
    """{product_id: qty} still out with stalls on open loans - sets broken into parts."""
    out = {}
    for r in conn.execute("""SELECT i.product_id, i.set_id, i.qty - i.returned_qty AS n FROM loan_items i
                             JOIN loans l ON l.id = i.loan_id
                             WHERE l.status = 'open' AND i.qty > i.returned_qty""").fetchall():
        if r["product_id"] is not None:
            out[r["product_id"]] = out.get(r["product_id"], 0) + r["n"]
        elif r["set_id"] is not None:
            for c in conn.execute("SELECT product_id, qty FROM set_products WHERE set_id = ?",
                                  (r["set_id"],)).fetchall():
                out[c["product_id"]] = out.get(c["product_id"], 0) + r["n"] * c["qty"]
    return out


EXPORT_COLUMNS = ["SKU", "Barcode", "Name", "Category", "Supplier", "Cost", "Price", "Qty", "On loan",
                  "Stock value"]


@app.route("/inventory/export.xlsx")
def inventory_export():
    """The products tab as an Excel file, with the same filters and order as on screen."""
    from io import BytesIO
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    sort, sdir = sort_args()
    rows, _, _ = product_rows(request.args.get("q", "").strip(), to_int(request.args.get("cat")),
                           request.args.get("low", ""), sort, sdir)
    lent = on_loan_qty(db())
    wb = Workbook()
    ws = wb.active
    ws.title = tr("Inventory")[:31]
    ws.append([tr(h) for h in EXPORT_COLUMNS])
    for p in rows:
        ws.append([p["sku"] or None, p.get("barcode") or None, p["name"], p.get("category"), p.get("supplier"),
                   whole(p["cost"]), whole(p["price"]), p["qty"], lent.get(p["id"], 0),
                   whole(p["cost"]) * max(p["qty"], 0)])
    for row in ws.iter_rows(min_row=2):
        for cell in row:             # staff-typed text starting with = + - @ must not run as a formula
            if isinstance(cell.value, str) and cell.value[:1] in ("=", "+", "-", "@"):
                cell.data_type = "s"
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for col in ("F", "G", "J"):
        for cell in ws[col][1:]:
            cell.number_format = "#,##0"
    for i, width in enumerate((14, 16, 36, 18, 18, 12, 12, 8, 10, 14), start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"inventory-{now_local()[:10]}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ------------------------------------------------- import from the shop's own spreadsheet
# importer.py understands the file; these routes are the three steps around it:
# read (file -> rows + a guess), check (what each row would do, nothing written), apply.
IMPORT_MAX_BYTES = (4 if ON_VERCEL else 8) * 1024 * 1024       # Vercel itself refuses more than 4.5 MB
IMPORT_FIELDS_HELP = ["Name", "SKU", "Barcode", "Category", "Supplier", "Cost", "Price", "Qty"]
IMPORT_GROUPS = {"new": "new", "update": "update", "error": "error"}      # everything else is "other"
IMPORT_CHANGE_LABELS = {"name": "Name", "sku": "SKU", "barcode": "Barcode", "category": "Category",
                        "supplier": "Supplier", "cost": "Cost", "price": "Price", "qty": "Qty", "restore": "restored"}


def import_existing(conn):
    return [dict(r) for r in conn.execute(
        "SELECT p.id, p.name, p.sku, p.barcode, p.brand, p.qty, p.price, p.cost, p.active,"
        "       c.name AS category, s.name AS supplier"
        " FROM products p LEFT JOIN categories c ON c.id = p.category_id"
        " LEFT JOIN suppliers s ON s.id = p.supplier_id").fetchall()]


def import_map_key(rows, header):
    import hashlib
    import importer
    return "import_map:" + hashlib.sha1(importer.signature(rows, header).encode()).hexdigest()[:16]


@app.route("/inventory/import")
def inventory_import():
    return render_template("import.html", max_mb=IMPORT_MAX_BYTES // (1024 * 1024))


@app.route("/inventory/import/template.xlsx")
def inventory_import_template():
    from io import BytesIO
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = tr("Products")[:31]
    ws.append([tr(h) for h in IMPORT_FIELDS_HELP])
    ws.append([tr("Example: 120mm fan"), "FAN-120", "8801234567890", tr("Fan"), None, 18000, 25000, 10])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for col, width in zip("ABCDEFGH", (34, 14, 16, 16, 16, 12, 12, 8)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="products-template.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/inventory/import/read", methods=["POST"])
def inventory_import_read():
    import importer
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify(ok=False, error=tr("Pick an Excel (.xlsx) or CSV file.")), 400
    data = f.read(IMPORT_MAX_BYTES + 1)
    if len(data) > IMPORT_MAX_BYTES:
        return jsonify(ok=False, error=tr("The file is larger than {n} MB.", n=IMPORT_MAX_BYTES // (1024 * 1024))), 400
    try:
        book = importer.read_file(f.filename, data)
    except ValueError as exc:
        return jsonify(ok=False, error=tr(str(exc))), 400
    except Exception:
        app.logger.exception("import: could not read %s", f.filename)
        return jsonify(ok=False, error=tr("This file could not be opened as Excel.")), 400
    sheets = []
    for sh in book:
        rows = [[c if isinstance(c, (int, float)) and not isinstance(c, bool) else (None if c is None else str(c))
                 for c in r] for r in sh["rows"]]
        header = importer.find_header(rows)
        mapping, how = importer.guess_mapping(rows, header)
        mapping = {str(k): v for k, v in mapping.items()}
        how = {str(k): v for k, v in how.items()}
        saved = db().execute("SELECT value FROM settings WHERE key = ?", (import_map_key(rows, header),)).fetchone()
        remembered = False
        if saved:
            try:
                mapping, how, remembered = json.loads(saved[0])["mapping"], {}, True
            except (ValueError, KeyError, TypeError):
                pass
        sheets.append({"name": sh["name"], "rows": rows, "header": header, "mapping": mapping, "how": how,
                       "remembered": remembered})
    best = max(range(len(sheets)), key=lambda i: (len(sheets[i]["mapping"]), len(sheets[i]["rows"])), default=0)
    return jsonify(ok=True, filename=f.filename, sheets=sheets, sheet=best)


def import_request():
    """The check/apply body, validated: (rows, header, mapping, update_existing, qty_mode, filename) or an error."""
    import importer
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return None, "Send the import as JSON."
    rows = body.get("rows")
    if not isinstance(rows, list) or len(rows) > importer.MAX_ROWS or not all(isinstance(r, list) for r in rows):
        return None, "The rows are missing or too many."
    clean = []
    for r in rows:
        clean.append([c if isinstance(c, (int, float)) and not isinstance(c, bool) else
                      (None if c is None else str(c)[:500]) for c in r[:importer.MAX_COLS]])
    header = body.get("header")
    if not isinstance(header, int) or not 0 <= header < len(clean):
        return None, "Pick the row that holds the column names."
    raw = body.get("mapping")
    if not isinstance(raw, dict):
        return None, "Say which column is which."
    mapping = {}
    for k, v in raw.items():
        col = to_int(k)
        if col is None or not 0 <= col < importer.MAX_COLS or v not in importer.FIELDS:
            return None, "Unknown column choice."
        if v in mapping.values():
            return None, "Each kind of value can come from one column only."
        mapping[col] = v
    mode = body.get("qty_mode") if body.get("qty_mode") in ("set", "add") else "set"
    return (clean, header, mapping, bool(body.get("update_existing", True)), mode,
            str(body.get("filename") or "")[:120]), None


def import_plan(req):
    import importer
    rows, header, mapping, update, mode, _ = req
    return importer.plan(rows, header, mapping, import_existing(db()), update_existing=update, qty_mode=mode)


@app.route("/inventory/import/check", methods=["POST"])
def inventory_import_check():
    import importer
    req, err = import_request()
    if err:
        return jsonify(ok=False, error=tr(err)), 400
    how = None
    if (request.get_json(silent=True) or {}).get("guess"):
        # the header row was changed: guess the columns again from that row
        mapping, how = importer.guess_mapping(req[0], req[1])
        req = (req[0], req[1], mapping, *req[3:])
    p = import_plan(req)
    out = p["rows"]
    # the page lists one group at a time (new / update / problems / the rest): up to 300 rows of each
    groups = {}
    for r in out:
        g = IMPORT_GROUPS.get(r["status"], "other")
        groups.setdefault(g, [])
        if len(groups[g]) < 300:
            groups[g].append(r)
    shown = sorted((r for rows in groups.values() for r in rows), key=lambda r: r["line"])
    for r in shown:
        if r["status"] == "update":
            r["note"] = ", ".join(tr(IMPORT_CHANGE_LABELS.get(c, c)) for c in r.get("changes") or [])
        else:
            r["note"] = "; ".join(tr(part) for part in (r.get("note") or "").split("; ") if part)
    return jsonify(ok=True, summary=p["summary"], rows=shown, total=len(out),
                   has_name="name" in req[2].values(),
                   mapping={str(k): v for k, v in req[2].items()} if how is not None else None,
                   how={str(k): v for k, v in how.items()} if how is not None else None)


@app.route("/inventory/import/apply", methods=["POST"])
def inventory_import_apply():
    import importer
    req, err = import_request()
    if err:
        return jsonify(ok=False, error=tr(err)), 400
    rows, header, mapping, update, mode, filename = req
    if "name" not in mapping.values():
        return jsonify(ok=False, error=tr("Pick the column that holds the product name.")), 400
    conn = db()
    plan = import_plan(req)
    todo = [r for r in plan["rows"] if r["status"] in ("new", "update")]
    who, at = actor(), now_local()
    reason = "imported from Excel"

    cats = {importer.fold(r["name"]): r["name"] for r in conn.execute("SELECT name FROM categories").fetchall()}
    sups = {importer.fold(r["name"]): r["name"] for r in conn.execute("SELECT name FROM suppliers").fetchall()}
    stmts = []                       # new categories and suppliers go first: the products look them up by name
    new, opening, changed, counted, delivered = [], [], [], [], {}

    def cat_name(v):
        if not v:
            return None
        k = importer.fold(v)
        if k not in cats:
            cats[k] = v
            stmts.append(("INSERT OR IGNORE INTO categories (name) VALUES (?)", (v,)))
        return cats[k]

    def sup_name(v):
        if not v:
            return None
        k = importer.fold(v)
        if k not in sups:
            sups[k] = v
            stmts.append(("INSERT INTO suppliers (name) VALUES (?)", (v,)))
        return sups[k]

    CAT = "(SELECT id FROM categories WHERE name = ?)"
    SUP = "(SELECT id FROM suppliers WHERE name = ? ORDER BY id LIMIT 1)"
    existing = {p["id"]: p for p in import_existing(conn)}
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'products'").fetchone()
    top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM products").fetchone()[0]
    next_id = max(int(seq[0]) if seq else 0, int(top or 0)) + 1
    added = updated = 0
    for r in todo:
        cname, sname = cat_name(r.get("category")), sup_name(r.get("supplier"))
        if r["status"] == "new":
            pid, next_id = next_id, next_id + 1
            qty = r.get("qty") or 0
            new.append((pid, r["sku"], r["name"], r.get("cost") or 0, r.get("price") or 0, qty, r["barcode"],
                        cname, sname, *product_stamp(r["sku"], r["name"], r["barcode"], None), at))
            if qty:
                opening.append((pid, qty, qty, reason, who, at))
            added += 1
            continue
        old = existing[r["id"]]
        ch = set(r.get("changes") or [])
        now = {f: r[f] if f in ch else old[f] for f in ("name", "sku", "barcode")}
        # NULL = leave it as it is now (the plan never changes anything to empty)
        changed.append((r["id"], *(r[f] if f in ch else None for f in ("name", "sku", "barcode", "cost", "price")),
                        cname if "category" in ch else None, sname if "supplier" in ch else None,
                        1 if "restore" in ch else None,
                        *product_stamp(now["sku"], now["name"], now["barcode"], old.get("brand"))))
        if "qty" in ch:
            if mode == "add":
                delivered[r["id"]] = r["qty"]
            else:
                counted.append((r["id"], r["new_qty"]))
        updated += 1
    stmts.append((f"""INSERT INTO products (id, sku, name, cost, price, qty, barcode, category_id, supplier_id,
                                            active, n_search, n_sku, n_barcode, created_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?, {CAT}, {SUP}, 1, ?, ?, ?, ?)""", new))
    stmts.append(("INSERT INTO inventory_logs (product_id, old_qty, new_qty, delta, reason, actor, created_at)"
                  " VALUES (?, 0, ?, ?, ?, ?, ?)", opening))
    for some in chunks(changed, 200):
        stmts.append(("WITH d(id, name, sku, barcode, cost, price, cat, sup, restored, n_search, n_sku, n_barcode) AS (VALUES "
                      + ", ".join("(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)" for _ in some) + """)
                      UPDATE products SET name = COALESCE(d.name, products.name), sku = COALESCE(d.sku, products.sku),
                          barcode = COALESCE(d.barcode, products.barcode), cost = COALESCE(d.cost, products.cost),
                          price = COALESCE(d.price, products.price),
                          category_id = CASE WHEN d.cat IS NULL THEN products.category_id
                                             ELSE (SELECT id FROM categories WHERE name = d.cat) END,
                          supplier_id = CASE WHEN d.sup IS NULL THEN products.supplier_id
                                             ELSE (SELECT id FROM suppliers WHERE name = d.sup ORDER BY id LIMIT 1) END,
                          active = COALESCE(d.restored, products.active),
                          n_search = d.n_search, n_sku = d.n_sku, n_barcode = d.n_barcode
                      FROM d WHERE products.id = d.id""", [v for row in some for v in row]))
    for some in chunks(list(delivered.items()), 200):
        stmts += stock_moves(dict(some), reason, who, at)
    for some in chunks(counted, 200):
        count = "WITH d(pid, n) AS (VALUES " + ", ".join("(?, ?)" for _ in some) + ") "
        flat = [v for row in some for v in row]
        stmts.append((count + """INSERT INTO inventory_logs (product_id, old_qty, new_qty, delta, reason, actor, created_at)
                                 SELECT p.id, p.qty, d.n, d.n - p.qty, ?, ?, ? FROM d JOIN products p ON p.id = d.pid
                                 WHERE p.qty <> d.n""", flat + [reason, who, at]))
        stmts.append((count + "UPDATE products SET qty = (SELECT n FROM d WHERE d.pid = products.id)"
                              " WHERE id IN (SELECT pid FROM d)", flat))
    stmts.append(("INSERT INTO settings (key, value) VALUES (?, ?)"
                  " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                  (import_map_key(rows, header), json.dumps({"mapping": {str(k): v for k, v in mapping.items()}}))))
    try:
        conn.script(stmts)
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        app.logger.warning("import aborted: %s", exc)
        msg = ("A code (SKU) in the file is already used by another product - nothing was imported."
               if "sku" in str(exc).lower() else "The import could not be saved - nothing was imported.")
        return jsonify(ok=False, error=tr(msg)), 400
    flash(f"Imported from {filename or 'Excel'}: {added} new, {updated} updated.", "ok")
    return jsonify(ok=True, added=added, updated=updated, redirect=url_for("inventory"))


@app.route("/inventory/search")
def inventory_search():
    """Live filter for the inventory bar: same rows as /inventory, but only the
    table body, so typing never reloads the page or rewrites the URL."""
    sort, sdir = sort_args()
    q = request.args.get("q", "").strip()
    cat_id = to_int(request.args.get("cat"))
    low = request.args.get("low", "")
    filtered = bool(q) or cat_id is not None or low in ("1", "on", "yes")
    offset = max(to_int(request.args.get("offset")) or 0, 0)
    rows, count, low_count = product_rows(q, cat_id, low, sort, sdir, offset=offset)
    return jsonify(
        rows=render_template("_inv_rows.html", products=rows),
        count=count, shown=offset + len(rows), more=offset + len(rows) < count,
        note=tr("{n} product(s)", n=count)
             + (tr(" - {n} at or under reorder level", n=low_count) if low_count else ""),
        empty=tr("No products match these filters." if filtered
                 else "No products yet - add your first one."),
    )


@app.route("/inventory/deleted")
def inventory_deleted():
    return redirect(url_for("inventory", tab="deleted"))


def product_form_errors(form):
    name = (form.get("name") or "").strip()
    if not name:
        return "Name is required."
    # parse_amount, not float(): float() takes 'nan', 'inf' and '1e9', and a NaN price
    # would poison every total it touches.
    cost = parse_amount(form.get("cost") or "0")
    price = parse_amount(form.get("price") or "0")
    try:
        qty = int(form.get("qty") or 0)
        low = int(form.get("low_stock_at") or 5)
    except ValueError:
        qty = low = None
    if cost is None or price is None or qty is None or low is None:
        return "Cost and price must be whole amounts, quantities whole numbers."
    if qty < 0 or low < 0:
        return "Values cannot be negative."
    if qty > MAX_STOCK or low > MAX_STOCK:
        return "That quantity is too large - was a barcode scanned into the box?"
    if (form.get("warranty_months") or "").strip() and months_of(form.get("warranty_months")) is None:
        return "Warranty must be 0 to 120 months, or empty to use the category's."
    return None


def form_values(form):
    return ((form.get("sku") or "").strip() or None,
            (form.get("name") or "").strip(),
            parse_amount(form.get("cost") or "0"),
            parse_amount(form.get("price") or "0"),
            int(form.get("qty") or 0),
            int(form.get("low_stock_at") or 5),
            (form.get("barcode") or "").strip() or None,
            (form.get("brand") or "").strip() or None,
            (form.get("model") or "").strip() or None,
            (form.get("specifications") or "").strip() or None,
            to_int(form.get("category_id")),
            to_int(form.get("supplier_id")))


def product_clash(exc):
    return ("That category or supplier was deleted meanwhile - pick another one."
            if "FOREIGN KEY" in str(exc).upper() else "That SKU already exists.")


def render_product_form(p, action):
    return render_template("product_form.html", p=p, action=action,
                           categories=category_rows(), suppliers=supplier_rows())


@app.route("/inventory/new", methods=["GET", "POST"])
def product_new():
    if request.method == "POST":
        err = product_form_errors(request.form)
        if err:
            flash(err, "error")
            return render_product_form(request.form, "Create")
        values = form_values(request.form)
        try:
            cur = db().execute(
                """INSERT INTO products (sku, name, cost, price, qty, low_stock_at, barcode,
                                         brand, model, specifications, category_id, supplier_id,
                                         active, n_search, n_sku, n_barcode, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (*values, *product_stamp(values[0], values[1], values[6], values[7]), now_local()))
            new_id = cur.lastrowid
            db().execute("UPDATE products SET warranty_months = ? WHERE id = ?",
                         (months_of(request.form.get("warranty_months")), new_id))
            if values[4]:
                # the opening stock is a stock move like any other
                db().execute("""INSERT INTO inventory_logs
                                (product_id, old_qty, new_qty, delta, reason, actor, created_at)
                                VALUES (?, 0, ?, ?, 'new product', ?, ?)""",
                             (new_id, values[4], values[4], actor(), now_local()))
            db().commit()
        except sqlite3.IntegrityError as exc:
            db().rollback()
            flash(product_clash(exc), "error")
            return render_product_form(request.form, "Create")
        flash("Product added.", "ok")
        return redirect(url_for("inventory"))
    return render_product_form(None, "Create")


@app.route("/inventory/<int:pid>/edit", methods=["GET", "POST"])
def product_edit(pid):
    p = db().execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
    if p is None:
        flash("Product not found.", "error")
        return redirect(url_for("inventory"))
    if request.method == "POST":
        err = product_form_errors(request.form)
        if err:
            flash(err, "error")
            return render_product_form(request.form, "Save")
        values = form_values(request.form)
        # The form may have been open for a while: apply what was changed on it (10 -> 12 is
        # +2) to the stock as it is now, so sales made meanwhile are not put back on the shelf.
        seen = to_int(request.form.get("qty_was"))
        delta = values[4] - (p["qty"] if seen is None else seen)
        stmts = []
        if delta:
            stmts += [("INSERT INTO stock_guards (id) SELECT 1 FROM products WHERE id = ? AND qty + ? < 0", (pid, delta)),
                      (LOG_SQL, log_params(pid, delta, "edited on product form"))]
        stmts.append(("""UPDATE products SET sku=?, name=?, cost=?, price=?, qty=qty+?, low_stock_at=?,
                              barcode=?, brand=?, model=?, specifications=?, category_id=?, supplier_id=?,
                              n_search=?, n_sku=?, n_barcode=?, warranty_months=?
                          WHERE id=?""",
                      (*values[:4], delta, *values[5:], *product_stamp(values[0], values[1], values[6], values[7]),
                       months_of(request.form.get("warranty_months")), pid)))
        try:
            db().script(stmts)
        except sqlite3.IntegrityError as exc:
            if "stock_guards" in str(exc):
                now = db().execute("SELECT qty FROM products WHERE id = ?", (pid,)).fetchone()
                flash(f"Cannot remove {-delta} - only {now['qty'] if now else 0} in stock.", "error")
            else:
                flash(product_clash(exc), "error")
            return render_product_form(request.form, "Save")
        flash("Product updated.", "ok")
        return redirect(url_for("inventory"))
    return render_product_form(p, "Save")


@app.route("/inventory/<int:pid>/adjust", methods=["GET", "POST"])
def product_adjust(pid):
    d = db()
    p = d.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
    if p is None:
        flash("Product not found.", "error")
        return redirect(url_for("inventory"))
    if request.method == "POST":
        try:
            qty = int(request.form.get("qty") or 0)
        except ValueError:
            qty = -1
        direction = request.form.get("direction")
        if direction not in ("in", "out"):
            flash("Pick stock in or stock out.", "error")
        elif qty <= 0:
            flash("Quantity must be a positive whole number.", "error")
        elif qty > MAX_STOCK:
            flash("That quantity is too large - was a barcode scanned into the box?", "error")
        else:
            if direction == "out" and not is_admin():
                # cashiers restock; taking stock out (damage, loss, shrinkage) needs the admin tier
                gate = admin_gate()
                if gate:
                    return gate          # PIN accepted -> falls through and applies at once
            delta = qty if direction == "in" else -qty
            reason = (request.form.get("reason") or "manual adjustment").strip()[:200]
            try:
                # Relative update in one transaction: a sale landing between the page
                # load and this POST is never overwritten, and stock can't go negative.
                d.script([
                    ("INSERT INTO stock_guards (id) SELECT 1 FROM products"
                     " WHERE id = ? AND qty + ? < 0", (pid, delta)),
                    (LOG_SQL, log_params(pid, delta, reason)),
                    ("UPDATE products SET qty = qty + ? WHERE id = ?", (delta, pid)),
                ])
            except sqlite3.IntegrityError:
                now = d.execute("SELECT qty FROM products WHERE id = ?", (pid,)).fetchone()
                flash(f"Cannot remove {qty} - only {now['qty'] if now else 0} in stock.", "error")
            else:
                now = d.execute("SELECT qty FROM products WHERE id = ?", (pid,)).fetchone()
                flash(f"Stock updated: {p['name']} now {now['qty']}.", "ok")
                return redirect(url_for("inventory"))
            p = d.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
    return render_template("adjust.html", p=p)


@app.route("/inventory/<int:pid>/delete", methods=["POST"])
def product_delete(pid):
    db().execute("UPDATE products SET active = 0 WHERE id = ?", (pid,))
    db().commit()
    flash("Product deleted. Restore it from Inventory > Deleted.", "ok")
    return redirect(url_for("inventory"))


@app.route("/inventory/<int:pid>/restore", methods=["POST"])
def product_restore(pid):
    db().execute("UPDATE products SET active = 1 WHERE id = ?", (pid,))
    db().commit()
    flash("Product restored.", "ok")
    return redirect(url_for("inventory", tab="deleted"))


@app.route("/inventory/<int:pid>/purge", methods=["POST"])
def product_purge(pid):
    out = db().execute("""SELECT DISTINCT l.ref FROM loan_items i JOIN loans l ON l.id = i.loan_id
                          WHERE l.status = 'open' AND i.product_id = ? ORDER BY l.id""", (pid,)).fetchall()
    if out:
        # The loan line would lose its product, and returned goods could not go back on the shelf.
        flash("Cannot delete permanently - it is still out on loan: " + ", ".join(r["ref"] for r in out) + ".", "error")
        return redirect(url_for("inventory", tab="deleted"))
    in_sets = db().execute("""SELECT s.name, s.active FROM set_products sp JOIN sets s ON s.id = sp.set_id
                              WHERE sp.product_id = ? AND (s.active = 1
                                    OR EXISTS (SELECT 1 FROM sale_items WHERE set_id = s.id)
                                    OR EXISTS (SELECT 1 FROM loan_items WHERE set_id = s.id))
                              ORDER BY s.active DESC, s.name""", (pid,)).fetchall()
    if in_sets and in_sets[0]["active"]:
        # Purging would silently drop it from these sets and change what they sell.
        flash("Cannot delete permanently - it is a component of: "
              + ", ".join(r["name"] for r in in_sets if r["active"]) + ". Edit those sets first.", "error")
        return redirect(url_for("inventory", tab="deleted"))
    if in_sets:
        flash("Cannot delete permanently - it was sold as part of a set, and refunds and warranty cards still "
              "need it. It stays hidden here.", "error")
        return redirect(url_for("inventory", tab="deleted"))
    db().execute("DELETE FROM products WHERE id = ?", (pid,))
    db().commit()
    flash("Product deleted permanently. Past sales are kept.", "ok")
    return redirect(url_for("inventory", tab="deleted"))


# --------------------------------------------------- categories inside inventory
@app.route("/inventory/categories/add", methods=["POST"])
def category_add():
    if bad_months(request.form.get("warranty_months")):
        flash("Warranty must be 0 to 120 months, or empty to use the shop default.", "error")
        return redirect(url_for("inventory", tab="categories"))
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Category name is required.", "error")
    else:
        try:
            db().execute("INSERT INTO categories (name, warranty_months, created_at) VALUES (?, ?, ?)",
                         (name, months_of(request.form.get("warranty_months")), now_local()))
            db().commit()
            flash("Category added.", "ok")
        except sqlite3.IntegrityError:
            db().rollback()
            flash("That category already exists.", "error")
    return redirect(url_for("inventory", tab="categories"))


@app.route("/inventory/categories/<int:cid>/edit", methods=["POST"])
def category_edit(cid):
    if bad_months(request.form.get("warranty_months")):
        flash("Warranty must be 0 to 120 months, or empty to use the shop default.", "error")
        return redirect(url_for("inventory", tab="categories"))
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Category name is required.", "error")
    else:
        try:
            db().execute("UPDATE categories SET name = ?, warranty_months = ? WHERE id = ?",
                         (name, months_of(request.form.get("warranty_months")), cid))
            db().commit()
            flash("Category saved.", "ok")
        except sqlite3.IntegrityError:
            db().rollback()
            flash("That category already exists.", "error")
    return redirect(url_for("inventory", tab="categories"))


@app.route("/inventory/categories/<int:cid>/delete", methods=["POST"])
def category_delete(cid):
    db().execute("DELETE FROM categories WHERE id = ?", (cid,))
    db().commit()
    flash("Category deleted. Products stay, they just lose the category.", "ok")
    return redirect(url_for("inventory", tab="categories"))


def active_products():
    return db().execute("""SELECT id, name, price, qty, sku, brand, model FROM products
                           WHERE active = 1 ORDER BY name""").fetchall()


def parse_set_components(form):
    ids = form.getlist("component_id")
    qtys = form.getlist("component_qty")
    picked = {}
    for pid_raw, qty_raw in zip(ids, qtys):
        pid = to_int(pid_raw)
        if pid is None:
            continue
        qty = to_int(qty_raw)
        if qty is None:              # empty means one; more digits than a number holds is a scan
            qty = MAX_STOCK + 1 if (qty_raw or "").strip().isdecimal() else 1
        if qty <= 0:
            continue
        picked[pid] = picked.get(pid, 0) + qty
    return list(picked.items())


def validate_set_components(components):
    if not components:
        return "A set needs at least one product component."
    if any(qty > MAX_STOCK for _, qty in components):
        return "That quantity is too large - was a barcode scanned into the box?"
    rows = db().execute("""SELECT id FROM products WHERE active = 1
                           AND id IN (%s)""" % ",".join("?" * len(components)),
                        tuple(pid for pid, _ in components)).fetchall()
    if len(rows) != len(components):
        return "Every component must be an active product."
    return None


def render_set_form(stored, products, action_url, submit_label):
    comps = {}
    if stored:
        for c in stored.get("components") or []:
            comps[c["product_id"] if "product_id" in c else c["id"]] = c["qty"]
    return render_template("set_form.html", stored=stored or {}, products=products,
                           components=comps, action_url=action_url,
                           submit_label=submit_label)


def save_set_components(conn, sid, components):
    conn.execute("DELETE FROM set_products WHERE set_id = ?", (sid,))
    for pid, qty in components:
        conn.execute("INSERT INTO set_products (set_id, product_id, qty) VALUES (?, ?, ?)",
                     (sid, pid, qty))


def keep_sold_set(conn, sid, name, comps):
    """Statements that freeze a set as it was sold, before its parts change. Refunds, loan
    returns and warranty cards look a set's parts up through set_id, so past sales and loans
    move to a hidden copy with the old parts; the set on the shelf keeps its id."""
    old = {r["product_id"]: r["qty"] for r in conn.execute(
        "SELECT product_id, qty FROM set_products WHERE set_id = ?", (sid,)).fetchall()}
    used = conn.execute("SELECT EXISTS (SELECT 1 FROM sale_items WHERE set_id = ?)"
                        " OR EXISTS (SELECT 1 FROM loan_items WHERE set_id = ?)", (sid, sid)).fetchone()[0]
    if old == dict(comps) or not used:
        return []
    copy = "(SELECT MAX(id) FROM sets)"
    return [("INSERT INTO sets (name, description, price, active, created_at)"
             " SELECT ?, description, price, 0, created_at FROM sets WHERE id = ?",
             (f"{name} (old {secrets.token_hex(4)})", sid)),
            (f"INSERT INTO set_products (set_id, product_id, qty) SELECT {copy}, product_id, qty"
             " FROM set_products WHERE set_id = ? ORDER BY id", (sid,)),
            (f"UPDATE sale_items SET set_id = {copy} WHERE set_id = ?", (sid,)),
            (f"UPDATE loan_items SET set_id = {copy} WHERE set_id = ?", (sid,))]


@app.route("/inventory/sets/new", methods=["GET", "POST"])
def set_new():
    if request.method == "GET":
        return render_set_form(None, active_products(), url_for("set_new"), "Create set")
    name = (request.form.get("name") or "").strip()
    desc = (request.form.get("description") or "").strip()
    price_raw = (request.form.get("price") or "").strip()
    price = parse_amount(price_raw) if price_raw else None
    comps = parse_set_components(request.form)
    err = None
    if price_raw and price is None:
        err = "Set price must be a whole amount, or empty for the parts total."
    elif not name:
        err = "Set name is required."
    elif price is not None and price < 0:
        err = "Set price cannot be negative."
    else:
        err = validate_set_components(comps)
    if err:
        flash(err, "error")
        return render_set_form({"name": name, "description": desc, "price": price,
                                "components": [{"product_id": pid, "qty": qty}
                                               for pid, qty in comps]},
                               active_products(), url_for("set_new"), "Create set")
    conn = db()
    try:
        cur = conn.execute("INSERT INTO sets (name, description, price, created_at)"
                           " VALUES (?, ?, ?, ?)", (name, desc or None, price, now_local()))
        sid = cur.lastrowid
        save_set_components(conn, sid, comps)
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("That set name already exists.", "error")
        return render_set_form({"name": name, "description": desc, "price": price,
                                "components": [{"product_id": pid, "qty": qty}
                                               for pid, qty in comps]},
                               active_products(), url_for("set_new"), "Create set")
    flash(f"Set {name} created.", "ok")
    return redirect(url_for("inventory", tab="sets"))


@app.route("/inventory/sets/<int:sid>/edit", methods=["GET", "POST"])
def set_edit(sid):
    conn = db()
    s = conn.execute("SELECT * FROM sets WHERE id = ? AND active = 1", (sid,)).fetchone()
    if s is None:
        flash("Set not found.", "error")
        return redirect(url_for("inventory", tab="sets"))
    s = dict(s)
    s["components"] = [{"product_id": c["id"], "qty": c["per_set"], "name": c["name"]}
                       for c in set_components(conn, sid)]
    if request.method == "GET":
        return render_set_form(s, active_products(), url_for("set_edit", sid=sid), "Save set")
    name = (request.form.get("name") or s["name"]).strip()
    desc = (request.form.get("description") or "").strip()
    price_raw = (request.form.get("price") or "").strip()
    price = parse_amount(price_raw) if price_raw else None
    comps = parse_set_components(request.form)
    err = None
    if price_raw and price is None:
        err = "Set price must be a whole amount, or empty for the parts total."
    elif not name:
        err = "Set name is required."
    elif price is not None and price < 0:
        err = "Set price cannot be negative."
    else:
        err = validate_set_components(comps)
    if err:
        flash(err, "error")
        s.update(name=name, description=desc, price=price,
                 components=[{"product_id": pid, "qty": qty} for pid, qty in comps])
        return render_set_form(s, active_products(), url_for("set_edit", sid=sid), "Save set")
    try:
        conn.script(keep_sold_set(conn, sid, s["name"], comps) + [
            ("UPDATE sets SET name = ?, description = ?, price = ? WHERE id = ?", (name, desc or None, price, sid)),
            ("DELETE FROM set_products WHERE set_id = ?", (sid,)),
            ("INSERT INTO set_products (set_id, product_id, qty) VALUES (?, ?, ?)",
             [(sid, pid, qty) for pid, qty in comps])])
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("That set name already exists.", "error")
        s.update(name=name, description=desc, price=price,
                 components=[{"product_id": pid, "qty": qty} for pid, qty in comps])
        return render_set_form(s, active_products(), url_for("set_edit", sid=sid), "Save set")
    flash(f"Set {name} updated.", "ok")
    return redirect(url_for("inventory", tab="sets"))


@app.route("/inventory/sets/<int:sid>/delete", methods=["POST"])
def set_delete(sid):
    conn = db()
    # Retired, not erased: past sales (and refunds of them) still need the set's parts.
    # The name is freed up so a new set can take it.
    conn.execute("UPDATE sets SET active = 0, name = name || ' (deleted #' || id || ')'"
                 " WHERE id = ? AND active = 1", (sid,))
    conn.commit()
    flash("Set deleted.", "ok")
    return redirect(url_for("inventory", tab="sets"))


# --------------------------------------------------------------------- POS
def clean_phone(raw):
    """Digits (and a leading +) only - spaces/dashes/parens dropped."""
    raw = (raw or "").strip()
    keep = "".join(ch for ch in raw if ch.isdigit() or ch == "+")
    return keep[:20]


def clean_note(raw):
    return (raw or "").strip()[:300]


def customer_data():
    return session.get("customer") or {}


def save_customer(phone, note):
    phone, note = clean_phone(phone), clean_note(note)
    if phone or note:
        session["customer"] = {"phone": phone, "note": note}
    else:
        session.pop("customer", None)
    session.modified = True
    return {"phone": phone, "note": note}


def is_fx():
    """True when the caller asked for the cart fragment instead of a page reload."""
    return request.headers.get("X-FX") == "1"


def cart_context():
    """Everything the cart column needs - one place, reused by /pos and by the partial."""
    d = db()
    entries, goods_total = cart_entries()
    cart_sets, set_total = set_entries()
    disc = cart_discounts(entries, cart_sets)
    goods_total = whole(goods_total + set_total) - disc_total(disc)
    pays = payment_lines()
    total, paid, vat = pay_totals(d, pays, goods_total)
    held = d.execute("SELECT * FROM held_carts ORDER BY id DESC").fetchall()
    _, cart_errors, _, shortages = cart_requirements(entries, cart_sets)
    return dict(cart=entries, cart_sets=cart_sets, total=total, goods_total=goods_total, disc=disc,
                vat=vat, short={s["id"]: s for s in shortages}, cart_errors=cart_errors,
                pays=pays, paid=paid, balance=max(total - paid, 0), change=max(paid - total, 0),
                held=held, customer=customer_data(), surcharge=surcharge_total(pays),
                q=(request.values.get("q") or "").strip(),
                cat=to_int(request.values.get("cat")),
                browse=(request.values.get("browse") or "").strip() == "1",
                open_pay=(request.values.get("open") or "").strip() == "1",
                pay_methods=payment_rows(active_only=True),
                NOTE_KEYS=[r["key"] for r in payment_rows(active_only=True) if r["requires_note"]],
                pm_map=payment_map(), stalls=lend_stalls())


def cart_partial():
    # _cart_panel.html carries its own #cart-panel wrapper, so the fragment is exactly
    # one element and erpFx can swap outerHTML without a wrapper to unwrap.
    return render_template("_cart_panel.html", **cart_context())


def pos_redirect(include_open=False):
    q = (request.values.get("q") or "").strip()
    cat = (request.values.get("cat") or "").strip()
    args = {}
    if q:
        args["q"] = q
    if cat:
        args["cat"] = cat
    if (request.values.get("browse") or "").strip():
        args["browse"] = "1"
    if include_open:
        args["open"] = "1"
    prune_discounts()
    if is_fx():
        return cart_partial()
    return redirect(url_for("pos", **args))


def cart_entries():
    cart = session.get("cart", {})
    entries = []
    clean = {}
    for pid, qty in cart.items():
        pid_i, qty_i = to_int(pid), to_int(qty)
        if pid_i is None or qty_i is None or qty_i <= 0:
            continue                                  # junk written into the session
        clean[str(pid_i)] = min(qty_i, MAX_QTY_PER_LINE)
    # one round trip for the whole cart, not one per line (each is a Turso request)
    found = {}
    if clean:
        marks = ",".join("?" for _ in clean)
        found = {r["id"]: r for r in db().execute(
            f"SELECT * FROM products WHERE active = 1 AND id IN ({marks})",
            tuple(int(k) for k in clean)).fetchall()}
    for key, qty_i in clean.items():
        p = found.get(int(key))
        if p is None:
            continue                                  # deleted or retired since it was added
        row = dict(p)
        row["qty"] = max(0, row["qty"])
        entries.append((row, qty_i))
    if clean != cart:
        session["cart"] = clean
    entries.sort(key=lambda e: e[0]["name"])
    total = whole(sum(p["price"] * q for p, q in entries))
    return entries, total


def set_components(conn, sid):
    return [dict(r) for r in conn.execute(
        """SELECT p.id, p.name, p.price, p.qty AS stock, sp.qty AS per_set,
                  p.category_id AS category_id
           FROM set_products sp
           JOIN products p ON p.id = sp.product_id
           WHERE sp.set_id = ? AND p.active = 1
           ORDER BY p.name""", (sid,)).fetchall()]


def missing_set_components(conn, sid):
    """Components whose product was deleted (or purged) - the set cannot be sold as-is."""
    out = []
    for r in conn.execute("""SELECT sp.product_id, p.name, p.active FROM set_products sp
                            LEFT JOIN products p ON p.id = sp.product_id
                            WHERE sp.set_id = ?""", (sid,)).fetchall():
        if r["name"] is None:
            out.append(f"product id {r['product_id']} (purged)")
        elif not r["active"]:
            out.append(f"{r['name']} (deleted)")
    return out


def set_price_of(s, comps):
    base = whole(sum(c["price"] * c["per_set"] for c in comps))
    if s.get("price") is not None:
        return whole(s["price"]), base
    return base, base


def set_entries():
    conn = db()
    out = []
    total = 0
    wanted = {}
    for sid, qty in list(session.get("sets", {}).items()):
        sid_i, qty_i = to_int(sid), to_int(qty)
        if sid_i is not None and qty_i is not None and qty_i > 0:
            wanted[sid_i] = qty_i
    if not wanted:
        return out, 0
    # two round trips for every set in the cart instead of two per set
    marks = ",".join("?" for _ in wanted)
    found = {r["id"]: r for r in conn.execute(
        f"SELECT * FROM sets WHERE active = 1 AND id IN ({marks})", tuple(wanted)).fetchall()}
    comps_by_set = {}
    for r in conn.execute(
            f"""SELECT sp.set_id, p.id, p.name, p.price, p.qty AS stock, sp.qty AS per_set,
                       p.category_id AS category_id
                FROM set_products sp JOIN products p ON p.id = sp.product_id
                WHERE sp.set_id IN ({marks}) AND p.active = 1
                ORDER BY p.name""", tuple(wanted)).fetchall():
        c = dict(r)
        comps_by_set.setdefault(c.pop("set_id"), []).append(c)
    for sid, qty in wanted.items():
        s = found.get(sid)
        if s is None:
            continue
        comps = comps_by_set.get(sid, [])
        s = dict(s)
        s["unit_price"], s["base_price"] = set_price_of(s, comps)
        s["components"] = comps
        out.append((s, qty))
        total += s["unit_price"] * qty
    out.sort(key=lambda e: e[0]["name"])
    return out, whole(total)


def cart_requirements(product_entries=None, cart_sets=None):
    if product_entries is None:
        product_entries, _ = cart_entries()
    if cart_sets is None:
        cart_sets, _ = set_entries()
    # every line was read a moment ago with its stock, so nothing is asked twice; the guard in
    # checkout_statements() has the last word if another till sells in between
    need, have = {}, {}
    for p, qty in product_entries:
        need[p["id"]] = need.get(p["id"], 0) + qty
        have[p["id"]] = (p["name"], p["qty"])
    for s, qty in cart_sets:
        for c in s["components"]:
            need[c["id"]] = need.get(c["id"], 0) + qty * c["per_set"]
            have.setdefault(c["id"], (c["name"], c["stock"]))
    remaining = {pid: max(have[pid][1] - req, 0) for pid, req in need.items()}
    short = [{"id": pid, "name": have[pid][0], "need": req, "stock": have[pid][1], "missing": req - have[pid][1]}
             for pid, req in need.items() if req > have[pid][1]]
    return need, [], remaining, short


def cart_goods_total(product_entries=None, cart_sets=None):
    if product_entries is None:
        product_entries, prod_total = cart_entries()
    else:
        prod_total = whole(sum(p["price"] * q for p, q in product_entries))
    if cart_sets is None:
        cart_sets, set_total = set_entries()
    else:
        set_total = whole(sum(s["unit_price"] * q for s, q in cart_sets))
    return whole(prod_total + set_total) - disc_total(cart_discounts(product_entries, cart_sets))


# ---- per-line discounts: session["disc"] = {"p<pid>" | "s<sid>": tögrög off that line}
def disc_entry(value):
    """(amount, qty it was given for) from a session/held-cart value: [amount, qty], or a
    bare amount from before quantities were stored (qty None = never scaled)."""
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return to_int(value[0]), to_int(value[1])
    return to_int(value), None


def cart_discounts(entries, cart_sets):
    """{line key: discount} for the lines in the cart. A discount given for 3 items shrinks in
    step when items are put back (20,000 off 3 -> 6,667 off 1), never grows past what was
    typed when more are added, and never exceeds the line's value."""
    raw = session.get("disc") or {}
    out = {}
    for key, q, gross in ([(f"p{p['id']}", q, whole(p["price"]) * q) for p, q in entries]
                          + [(f"s{s['id']}", q, whole(s["unit_price"]) * q) for s, q in cart_sets]):
        amount, given_for = disc_entry(raw.get(key))
        if not amount or amount <= 0:
            continue
        if given_for and q < given_for:
            amount = int(amount * q / given_for + 0.5)
        if amount > 0:
            out[key] = min(amount, gross)
    return out


def disc_total(disc):
    return sum(disc.values())


def prune_discounts():
    """Drop discounts whose line has left the cart (removed, decremented to 0, cleared)."""
    disc = session.get("disc") or {}
    if not disc:
        return
    have = {f"p{k}" for k in (session.get("cart") or {})} | {f"s{k}" for k in (session.get("sets") or {})}
    kept = {k: v for k, v in disc.items() if k in have}
    if kept != disc:
        session["disc"] = kept


@app.route("/pos/disc/<kind>/<int:iid>", methods=["POST"])
def pos_disc(kind, iid):
    """Money off one cart line (any cashier). 0 or empty clears it."""
    if kind not in ("p", "s"):
        abort(404)
    entries, _ = cart_entries()
    cart_sets, _ = set_entries()
    lines = ({p["id"]: (p, whole(p["price"]) * q) for p, q in entries} if kind == "p"
             else {s["id"]: (s, whole(s["unit_price"]) * q) for s, q in cart_sets})
    if iid not in lines:
        flash("That item is not in the cart.", "error")
        return pos_redirect()
    row, gross = lines[iid]
    qty = to_int((session.get("cart") if kind == "p" else session.get("sets") or {}).get(str(iid))) or 1
    raw = (request.form.get("amount") or "").replace(",", "").replace(" ", "").strip()
    amount = 0 if raw == "" else to_int(raw)
    if amount is None or amount < 0 or amount > gross:
        flash(f"Discount for {row['name']} must be a whole amount from 0 to {money(gross)}.", "error")
        return pos_redirect()
    disc = dict(session.get("disc") or {})
    if amount:
        disc[f"{kind}{iid}"] = [amount, qty]
    else:
        disc.pop(f"{kind}{iid}", None)
    session["disc"] = disc
    return pos_redirect()


def set_catalog(q="", cat_id=None, need=None):
    """Active sets with their parts, price and how many can still be sold. `need` is what
    the cart already takes from stock; pass it in when the caller has it (saves 4 queries)."""
    conn = db()
    sets = [dict(r) for r in conn.execute(
        """SELECT s.* FROM sets s WHERE s.active = 1 ORDER BY s.name""").fetchall()]
    if not sets:
        return []
    wanted = query_words(q)
    if need is None:
        need, _, _, _ = cart_requirements()
    # One query for the parts of every set; a part whose product is gone makes the set unsellable.
    comps_by_set, missing_by_set = {}, {}
    for r in conn.execute("""SELECT sp.set_id, sp.product_id, p.id, p.name, p.price, p.qty AS stock,
                                    sp.qty AS per_set, p.category_id AS category_id, p.active
                            FROM set_products sp LEFT JOIN products p ON p.id = sp.product_id
                            ORDER BY p.name""").fetchall():
        if r["active"]:
            comps_by_set.setdefault(r["set_id"], []).append(
                {k: r[k] for k in ("id", "name", "price", "stock", "per_set", "category_id")})
        elif r["name"] is None:
            missing_by_set.setdefault(r["set_id"], []).append(f"product id {r['product_id']} (purged)")
        else:
            missing_by_set.setdefault(r["set_id"], []).append(f"{r['name']} (deleted)")
    out = []
    for s in sets:
        comps = comps_by_set.get(s["id"], [])
        missing = missing_by_set.get(s["id"], [])
        if cat_id is not None and not any(c.get("category_id") == cat_id for c in comps):
            continue
        price, base = set_price_of(s, comps)
        if wanted:
            # same rule the browse box uses: every word must appear somewhere
            hay = norm(" ".join([s.get("name") or "", s.get("description") or ""]
                                + [c["name"] or "" for c in comps]
                                + [s.get("sku") or "", s.get("brand") or ""]))
            if not all(norm(w) in hay for w in wanted):
                continue
        max_add = 9999
        for c in comps:
            max_add = min(max_add, (c["stock"] - need.get(c["id"], 0)) // max(c["per_set"], 1))
        s.update(components=comps, unit_price=price, base_price=base,
                 available=0 if missing else max(0, max_add), component_count=len(comps),
                 short=[c["name"] for c in comps
                        if c["stock"] - need.get(c["id"], 0) < c["per_set"]] + missing,
                 missing=missing)
        out.append(s)
    return out


def add_set_to_cart(sid, qty=1):
    conn = db()
    s = conn.execute("SELECT * FROM sets WHERE id = ? AND active = 1", (sid,)).fetchone()
    if s is None:
        return "Set not found."
    comps = set_components(conn, sid)
    if not comps:
        return f"{s['name']} has no components."
    missing = missing_set_components(conn, sid)
    if missing:
        return f"{s['name']} cannot be sold - component missing: {', '.join(missing)}."
    cart_sets = session.get("sets", {})
    key = str(sid)
    cart_sets[key] = cart_sets.get(key, 0) + qty
    session["sets"] = cart_sets
    return None


def payment_lines():
    return session.get("payments", [])


def pos_cat_arg():
    """('sets', None) for the sets shelf, (None, id) for a category - 0 means 'no category' -
    and (None, None) for the landing page."""
    raw = (request.args.get("cat") or "").strip()
    if raw == "sets":
        return "sets", None
    return None, to_int(raw)


def category_filter(cat_id):
    if cat_id == 0:
        return " AND p.category_id IS NULL", []
    return " AND p.category_id = ?", [cat_id]


@app.route("/")
@app.route("/pos")
def pos():
    q = request.args.get("q", "").strip()
    shelf, cat_id = pos_cat_arg()
    home = not q and cat_id is None and shelf is None
    d = db()
    products = []
    if not home and shelf is None:
        # The landing page shows categories only, so it never pulls the whole catalogue.
        sql = """SELECT p.*, c.name AS category FROM products p
                 LEFT JOIN categories c ON c.id = p.category_id
                 WHERE p.active = 1"""
        args = []
        if q:
            clause, extra = all_words(product_columns(), q)
            if clause:
                sql += f" AND {clause}"
                args += extra
        if cat_id is not None:
            extra_sql, extra = category_filter(cat_id)
            sql += extra_sql
            args += extra
        sql += " ORDER BY (p.qty <= 0), p.name"
        products = d.execute(sql, args).fetchall()

    chips = [dict(r) for r in d.execute(
        """SELECT c.id, c.name, COUNT(p.id) AS n, COALESCE(SUM(p.qty), 0) AS stock, 0 AS loose
           FROM categories c LEFT JOIN products p ON p.category_id = c.id AND p.active = 1
           GROUP BY c.id
           UNION ALL
           SELECT 0, 'No category', COUNT(*), COALESCE(SUM(qty), 0), 1 FROM products
           WHERE active = 1 AND category_id IS NULL
           ORDER BY 5, 2""").fetchall()]
    if not chips[-1]["n"]:
        chips.pop()                      # every product has a category

    entries, goods_total = cart_entries()
    cart_sets, set_total = set_entries()
    disc = cart_discounts(entries, cart_sets)
    goods_total = whole(goods_total + set_total) - disc_total(disc)
    pays = payment_lines()
    total, paid, vat = pay_totals(d, pays, goods_total)
    held = d.execute("SELECT * FROM held_carts ORDER BY id DESC").fetchall()
    need, cart_errors, _, shortages = cart_requirements(entries, cart_sets)
    sets_for_pos = set_catalog(q, None, need)
    short_by_id = {s["id"]: s for s in shortages}
    cat_name = next((c["name"] for c in chips if c["id"] == cat_id), "Products")
    return render_template("pos.html", products=products, cart=entries, total=total,
                           goods_total=goods_total, disc=disc, vat=vat, sets=sets_for_pos,
                           cart_sets=cart_sets, short=short_by_id,
                           cart_errors=cart_errors, home=home, shelf=shelf,
                           cat_name="Sets" if shelf else cat_name, q=q, cat=cat_id,
                           pays=pays, paid=paid, balance=max(total - paid, 0),
                           change=max(paid - total, 0), categories=chips, held=held,
                           customer=customer_data(), surcharge=surcharge_total(pays),
                           surcharge_rates={r["key"]: r["commission_percent"]
                                            for r in payment_rows(active_only=True)
                                            if r["commission_mode"] == "SURCHARGE"
                                            and r["commission_percent"]},
                           open_pay=request.args.get("open") == "1",
                           pay_methods=payment_rows(active_only=True),
                           NOTE_KEYS=[r["key"] for r in payment_rows(active_only=True)
                                      if r["requires_note"]],
                           pm_map=payment_map(), stalls=lend_stalls())


@app.route("/pos/search")
def pos_search():
    """Live autocomplete: matches name, SKU, barcode and brand at the same time."""
    q = (request.args.get("q") or "").strip()
    cat_id = to_int(request.args.get("cat"))
    sql = """SELECT p.id, p.name, p.price, p.qty, IFNULL(p.sku,'') AS sku,
                    IFNULL(p.barcode,'') AS barcode, c.name AS category, p.low_stock_at
             FROM products p LEFT JOIN categories c ON c.id = p.category_id
             WHERE p.active = 1"""
    args = []
    if q:
        clause, extra = all_words(product_columns(), q)
        if clause:
            sql += f" AND {clause}"
            args += extra
    if cat_id is not None:
        extra_sql, extra = category_filter(cat_id)
        sql += extra_sql
        args += extra
    lim = min(max(to_int(request.args.get("limit")) or 8, 1), 200)
    sql += " ORDER BY (p.qty <= 0), p.name LIMIT ?"
    args.append(lim)
    out = []
    for r in db().execute(sql, args).fetchall():
        out.append({
            "id": r["id"], "name": r["name"], "price": money(r["price"]),
            "price_num": whole(r["price"]), "amount": whole(r["price"]), "qty": r["qty"],
            "code": r["barcode"] or r["sku"], "category": r["category"] or "",
            "low": r["low_stock_at"],
        })
    return jsonify(out)


@app.route("/pos/scan", methods=["POST"])
def pos_scan():
    value = (request.form.get("barcode") or "").strip()
    if not value:
        flash("Scan a barcode or type a SKU.", "error")
        return pos_redirect()
    rows = db().execute("""SELECT * FROM products WHERE active = 1
                           AND (n_barcode = ? OR n_sku = ?)
                           ORDER BY name""", (norm(value), norm(value))).fetchall()
    if not rows:
        flash(f"Barcode scan “{value}” - no product matches.", "error")
    elif len(rows) > 1:
        names = "; ".join(f"{r['name']} ({r['barcode'] or r['sku'] or '-'}, {r['qty']} in stock)"
                          for r in rows)
        flash(f"Barcode “{value}” matches several products: {names}. Search and pick one.",
              "error")
    else:
        row = rows[0]
        if row["qty"] <= 0:
            flash(f"{row['name']} has no stock.", "error")
        else:
            err = add_to_cart(row["id"], row["name"], row["qty"])
            if err:
                flash(err, "error")
            else:
                flash(f"Scanned {row['name']} - {money(row['price'])}.", "ok")
    return pos_redirect()


def add_to_cart(pid, name, qty_available=None):
    cart = session.get("cart", {})
    key = str(pid)
    if key not in cart and len(cart) >= MAX_CART_LINES:
        return f"Cart already holds {MAX_CART_LINES} different items - sell or clear some first."
    cart[key] = cart.get(key, 0) + 1
    session["cart"] = cart
    return None


@app.route("/pos/add/<int:pid>", methods=["POST"])
def pos_add(pid):
    p = db().execute("SELECT * FROM products WHERE id = ? AND active = 1", (pid,)).fetchone()
    if p is None:
        flash("Product not found.", "error")
    else:
        err = add_to_cart(pid, p["name"], p["qty"])
        if err:
            flash(err, "error")
    return pos_redirect()


@app.route("/pos/add", methods=["POST"])
def pos_add_many():
    """Several quick taps in one request: pid repeated once per tap, in tap order."""
    pids = [p for p in map(to_int, request.form.getlist("pid")[:MAX_CART_LINES * 5]) if p is not None]
    marks = ",".join("?" for _ in set(pids))
    names = {r["id"]: r["name"] for r in db().execute(
        f"SELECT id, name FROM products WHERE active = 1 AND id IN ({marks})", tuple(set(pids))).fetchall()}
    problems = []
    for pid in pids:
        err = add_to_cart(pid, names[pid]) if pid in names else "Product not found."
        if err and err not in problems:
            problems.append(err)
    for err in problems:
        flash(err, "error")
    return pos_redirect()


@app.route("/pos/add/set/<int:sid>", methods=["POST"])
def pos_add_set(sid):
    s = db().execute("SELECT name FROM sets WHERE id = ? AND active = 1", (sid,)).fetchone()
    err = add_set_to_cart(sid)
    if err:
        flash(err, "error")
    else:
        flash(f"Added set {s['name']} to cart.", "ok")
    return pos_redirect()


@app.route("/pos/add/set/<int:sid>/items", methods=["POST"])
def pos_add_set_items(sid):
    """Load a set's component products into the cart (not a single "set" line).

    A set with its own price goes in as one line: its parts would ring up at their
    separate prices, not the price on the tile."""
    conn = db()
    s = conn.execute("SELECT * FROM sets WHERE id = ? AND active = 1", (sid,)).fetchone()
    if s is None:
        flash("Set not found.", "error")
        return pos_redirect()
    if s["price"] is not None:
        return pos_add_set(sid)
    missing = missing_set_components(conn, sid)
    if missing:
        flash(f"{s['name']} cannot be added - component missing: {', '.join(missing)}.", "error")
        return pos_redirect()
    need, _, _, _ = cart_requirements()
    added, blocked = [], []
    for c in set_components(conn, sid):
        placed = 0
        for _ in range(max(c["per_set"], 1)):
            if need.get(c["id"], 0) + 1 > c["stock"]:
                break
            add_to_cart(c["id"], c["name"], c["stock"])
            need[c["id"]] = need.get(c["id"], 0) + 1
            placed += 1
        if placed == c["per_set"]:
            added.append(f"{c['name']} x{placed}")
        else:
            blocked.append(f"{c['name']} (need {c['per_set']}, only {c['stock']} in stock)")
    if added:
        flash(f"{s['name']} loaded: " + ", ".join(added) + ".", "ok")
    if blocked:
        flash(f"{s['name']} - not enough stock: " + ", ".join(blocked) + ".", "error")
    return pos_redirect()


@app.route("/pos/dec/set/<int:sid>", methods=["POST"])
def pos_dec_set(sid):
    cart_sets = session.get("sets", {})
    key = str(sid)
    if cart_sets.get(key, 0) <= 1:
        cart_sets.pop(key, None)
    else:
        cart_sets[key] -= 1
    session["sets"] = cart_sets
    return pos_redirect()


@app.route("/pos/remove/set/<int:sid>", methods=["POST"])
def pos_remove_set(sid):
    cart_sets = session.get("sets", {})
    cart_sets.pop(str(sid), None)
    session["sets"] = cart_sets
    return pos_redirect()


@app.route("/pos/dec/<int:pid>", methods=["POST"])
def pos_dec(pid):
    cart = session.get("cart", {})
    key = str(pid)
    if cart.get(key, 0) <= 1:
        cart.pop(key, None)
    else:
        cart[key] -= 1
    session["cart"] = cart
    return pos_redirect()


@app.route("/pos/remove/<int:pid>", methods=["POST"])
def pos_remove(pid):
    cart = session.get("cart", {})
    cart.pop(str(pid), None)
    session["cart"] = cart
    return pos_redirect()


@app.route("/pos/clear", methods=["POST"])
def pos_clear():
    empty_till()
    session["once"] = secrets.token_hex(12)
    return pos_redirect()


# held carts -----------------------------------------------------------------
def empty_till():
    """A clean till: the next customer must not inherit this one's phone, note or VAT."""
    session.update(cart={}, sets={}, payments=[], disc={}, customer={}, vat=False)


def held_blob():
    """The whole till as JSON. v travels with it: a held cart written by an older build is
    recognisable at resume time instead of being merged into a cart shaped differently."""
    return json.dumps({"v": HELD_SCHEMA, "cart": session.get("cart", {}), "sets": session.get("sets", {}),
                       "payments": payment_lines(), "disc": session.get("disc") or {},
                       "customer": customer_data(), "vat": bool(session.get("vat"))})


@app.route("/pos/hold", methods=["POST"])
def pos_hold():
    cart = session.get("cart", {})
    cart_sets = session.get("sets", {})
    pays = payment_lines()
    if not cart and not cart_sets and not pays:
        flash("Nothing to hold - cart is empty.", "error")
        return pos_redirect()
    label = (request.form.get("label") or "").strip() or "Held cart"
    db().execute("INSERT INTO held_carts (label, data, created_at) VALUES (?, ?, ?)",
                 (label, held_blob(), now_local()))
    db().commit()
    empty_till()
    flash(f"Cart held: {label}.", "ok")
    return pos_redirect()


@app.route("/pos/hold/<int:hid>/resume", methods=["POST"])
def pos_hold_resume(hid):
    row = db().execute("SELECT * FROM held_carts WHERE id = ?", (hid,)).fetchone()
    if row is None:
        flash("Held cart not found.", "error")
        return pos_redirect()
    try:
        data = json.loads(row["data"])
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict) or data.get("v", HELD_SCHEMA) != HELD_SCHEMA:
        version = data.get("v", "unset") if isinstance(data, dict) else "unreadable"
        flash(f"Held cart '{row['label']}' was written by an older version "
              f"(v{version}) - delete it and rebuild the cart.", "error")
        return pos_redirect()
    # Claim it first: if another till resumed it a moment ago, this one gets nothing.
    claimed = db().execute("DELETE FROM held_carts WHERE id = ?", (hid,))
    db().commit()
    if not claimed.rowcount:
        flash("Held cart not found.", "error")
        return pos_redirect()
    # Resuming swaps carts rather than merging them: whatever is on the till now is
    # held under its own name first, so nothing the cashier rang up is lost.
    swapped = None
    if session.get("cart") or session.get("sets") or payment_lines():
        swapped = tr("Previous cart")
        db().execute("INSERT INTO held_carts (label, data, created_at) VALUES (?, ?, ?)",
                     (swapped, held_blob(), now_local()))
        db().commit()
    empty_till()
    cust = data.get("customer") if isinstance(data.get("customer"), dict) else {}
    save_customer(str(cust.get("phone") or ""), str(cust.get("note") or ""))
    session["vat"] = data.get("vat") is True
    cart = {}
    cart_blob = data.get("cart") if isinstance(data.get("cart"), dict) else {}
    sets_blob = data.get("sets") if isinstance(data.get("sets"), dict) else {}
    for pid, qty in cart_blob.items():
        pid_i, qty_i = to_int(pid), to_int(qty)
        if pid_i is None or not qty_i:
            continue
        cart[str(pid_i)] = min(cart.get(str(pid_i), 0) + qty_i, MAX_QTY_PER_LINE)
    cart_sets = {}
    for sid, qty in sets_blob.items():
        sid_i, qty_i = to_int(sid), to_int(qty)
        if sid_i is None or not qty_i:
            continue
        cart_sets[str(sid_i)] = min(cart_sets.get(str(sid_i), 0) + qty_i, MAX_QTY_PER_LINE)
    session["cart"] = cart
    session["sets"] = cart_sets
    disc_blob = data.get("disc") if isinstance(data.get("disc"), dict) else {}
    session["disc"] = {k: [a, n or 1] if n else a
                       for k, (a, n) in ((str(k), disc_entry(v)) for k, v in disc_blob.items())
                       if a and a > 0 and k[:1] in ("p", "s")}
    methods = payment_map()
    kept = []
    for pay in data.get("payments") or []:
        # only well-formed lines for a method that still exists; anything else would
        # crash the totals later
        if not isinstance(pay, dict) or pay.get("method") not in methods:
            continue
        try:
            raw_amount = float(pay.get("amount"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(raw_amount):            # NaN / inf would crash whole()
            continue
        amount = whole(raw_amount)
        if amount > 0:
            kept.append({"method": pay["method"], "amount": amount,
                         "note": clean_pay_note(pay.get("note"))})
    session["payments"] = kept
    flash(f"Resumed held cart: {row['label']}.", "ok")
    if swapped:
        flash("The cart you had is held as \"Previous cart\".", "ok")
    return pos_redirect()


@app.route("/pos/hold/<int:hid>/delete", methods=["POST"])
def pos_hold_delete(hid):
    db().execute("DELETE FROM held_carts WHERE id = ?", (hid,))
    db().commit()
    flash("Held cart deleted.", "ok")
    return pos_redirect()


# payment split lines -------------------------------------------------------
def valid_method(method):
    rows = {r["key"]: dict(r) for r in payment_rows(active_only=True)}
    return rows.get(method)


def clean_pay_note(raw):
    return (raw or "").strip()[:300]


def note_required(pm):
    return bool(pm and pm.get("requires_note"))


def pay_note_error(pm, raw):
    """Error text when a method demands a note (e.g. Leasing) and none was typed."""
    if note_required(pm) and not clean_pay_note(raw):
        return (f"{pm['label']} payment needs a note - type which leasing app or "
                "provider the client used.")
    return None


def note_of(pm, raw):
    return clean_pay_note(raw) if note_required(pm) else ""


AMOUNT_RE = re.compile(r"\d+(?:\.0{1,2})?\Z")
MAX_AMOUNT = 9_999_999_999      # ten digits; a 12-13 digit barcode scanned into a money box is not money
MAX_STOCK = 999_999


def parse_amount(raw):
    """Whole tögrög: '12,000', '12000' and '12000.00' pass; '12.50', '1.2.3' and
    '12,,000' are rejected, not bent."""
    raw = (raw or "").strip().replace(CURRENCY, "")
    if ",," in raw:
        return None
    raw = raw.replace(",", "")
    if not AMOUNT_RE.match(raw):
        return None
    amount = int(raw.split(".")[0])
    return amount if amount <= MAX_AMOUNT else None


def too_many_digits(raw):
    return len(re.sub(r"\D", "", raw or "")) > len(str(MAX_AMOUNT))


@app.route("/pos/pay", methods=["POST"])
def pos_pay():
    if not (request.form.get("amount") or "").strip():
        return pos_pay_exact()               # a method button with no amount pays the rest
    pm = valid_method(request.form.get("method", ""))
    if pm is None:
        flash("Pick a valid payment method.", "error")
        return pos_redirect(True)
    amount = parse_amount(request.form.get("amount"))
    if amount is None and too_many_digits(request.form.get("amount")):
        flash("That amount is too large - was a barcode scanned into the box?", "error")
        return pos_redirect(True)
    if amount is None or amount <= 0:
        flash("Payment amount must be greater than zero.", "error")
        return pos_redirect(True)
    err = pay_note_error(pm, request.form.get("note"))
    if err:
        flash(err, "error")
        return pos_redirect(True)
    pays = payment_lines()
    pays.append({"method": pm["key"], "amount": whole(amount),
                 "note": note_of(pm, request.form.get("note"))})
    session["payments"] = pays
    return pos_redirect(True)


@app.route("/pos/pay/exact", methods=["POST"])
def pos_pay_exact():
    pm = valid_method(request.form.get("method", ""))
    if pm is None:
        flash("Pick a valid payment method.", "error")
        return pos_redirect(True)
    err = pay_note_error(pm, request.form.get("note"))
    if err:
        flash(err, "error")
        return pos_redirect(True)
    goods_total = cart_goods_total()
    pays = payment_lines()
    total, paid, _ = pay_totals(db(), pays, goods_total)
    remaining = whole(total - paid)
    if remaining <= 0:
        flash("Already fully paid.", "ok")
    else:
        pays.append({"method": pm["key"], "amount": remaining,
                     "note": note_of(pm, request.form.get("note"))})
        session["payments"] = pays
    return pos_redirect(True)


@app.route("/pos/pay/remove/<int:idx>", methods=["POST"])
def pos_pay_remove(idx):
    pays = payment_lines()
    if 0 <= idx < len(pays):
        pays.pop(idx)
    session["payments"] = pays
    return pos_redirect(True)


@app.route("/pos/pay/clear", methods=["POST"])
def pos_pay_clear():
    session["payments"] = []
    return pos_redirect(True)


@app.route("/pos/vat", methods=["POST"])
def pos_vat():
    session["vat"] = bool(request.form.get("vat"))
    goods_total = cart_goods_total()
    if request.headers.get("X-Requested-With") == "xhr":
        return jsonify(pay_state(payment_lines(), goods_total))
    return pos_redirect(True)


@app.route("/pos/customer", methods=["POST"])
def pos_customer():
    cust = save_customer(request.form.get("customer_phone"),
                         request.form.get("customer_note"))
    if request.headers.get("X-Requested-With") == "xhr":
        return jsonify({"ok": True, "customer": cust})
    return pos_redirect(True)


def pay_state(pays, goods_total):
    pm = payment_map()
    total, paid, vat = pay_totals(db(), pays, goods_total)
    lines = []
    for i, p in enumerate(pays):
        m = pm.get(p["method"])
        percent = (m or {}).get("commission_percent") or 0
        mode = (m or {}).get("commission_mode")
        fee = surcharge_of(m, p["amount"]) or absorbed_of(m, p["amount"])
        note = clean_pay_note(p.get("note"))
        needs_note = note_required(m) and not note
        lines.append({"idx": i, "method": p["method"],
                      "label": tr((m or {}).get("label", p["method"])),
                      "amount": whole(p["amount"]), "fee": whole(fee),
                      "mode": mode if fee else None, "percent": percent,
                      "note": note, "needs_note": needs_note,
                      "api": f"/pos/api/pay/remove/{i}"})
    missing_note = any(l["needs_note"] for l in lines)
    return {"ok": True, "goods": whole(goods_total), "vat": vat, "total": total,
            "surcharge": surcharge_total(pays),
            "paid": paid, "balance": max(whole(total - paid), 0),
            "change": max(whole(paid - total), 0), "lines": lines,
            "can_complete": (bool(pays) or total <= 0) and (total - paid) <= 0 and not missing_note}


@app.route("/pos/api/pay", methods=["POST"])
def pos_api_pay():
    if not (request.form.get("amount") or "").strip():
        return pos_api_pay_exact()           # a method button with no amount pays the rest
    pm = valid_method(request.form.get("method", ""))
    if pm is None:
        return jsonify(ok=False, error="Pick a valid payment method.")
    amount = parse_amount(request.form.get("amount"))
    if amount is None and too_many_digits(request.form.get("amount")):
        return jsonify(ok=False, error="That amount is too large - was a barcode scanned into the box?")
    if amount is None or amount <= 0:
        return jsonify(ok=False, error="Payment amount must be greater than zero.")
    err = pay_note_error(pm, request.form.get("note"))
    if err:
        return jsonify(ok=False, error=err)
    pays = payment_lines()
    pays.append({"method": pm["key"], "amount": whole(amount),
                 "note": note_of(pm, request.form.get("note"))})
    session["payments"] = pays
    goods_total = cart_goods_total()
    return jsonify(pay_state(pays, goods_total))


@app.route("/pos/api/pay/exact", methods=["POST"])
def pos_api_pay_exact():
    pm = valid_method(request.form.get("method", ""))
    if pm is None:
        return jsonify(ok=False, error="Pick a valid payment method.")
    err = pay_note_error(pm, request.form.get("note"))
    if err:
        return jsonify(ok=False, error=err)
    goods_total = cart_goods_total()
    pays = payment_lines()
    total, paid, _ = pay_totals(db(), pays, goods_total)
    remaining = whole(total - paid)
    if remaining <= 0:
        return jsonify(ok=False, error="Already fully paid.")
    pays.append({"method": pm["key"], "amount": remaining,
                 "note": note_of(pm, request.form.get("note"))})
    session["payments"] = pays
    return jsonify(pay_state(pays, goods_total))


@app.route("/pos/api/pay/remove/<int:idx>", methods=["POST"])
def pos_api_pay_remove(idx):
    pays = payment_lines()
    if 0 <= idx < len(pays):
        pays.pop(idx)
    session["payments"] = pays
    goods_total = cart_goods_total()
    return jsonify(pay_state(pays, goods_total))


def sold_out_culprit(conn, need, entries, cart_sets):
    """Name the line stock ran out from - the guard only says 'no'."""
    names = {p["id"]: p["name"] for p, _ in entries}
    for s, _ in cart_sets:
        for c in s["components"]:
            names.setdefault(c["id"], c["name"])
    ids = list(need)
    if not ids:
        return "an item"
    slots = ", ".join(["?"] * len(ids))
    stock = {r["id"]: r["qty"] for r in conn.execute(
        f"SELECT id, qty FROM products WHERE id IN ({slots})", tuple(ids)).fetchall()}
    for pid, qty in need.items():
        if stock.get(pid, -1) < qty:
            return names.get(pid, f"item {pid}")
    return "an item"


def drop_gone_lines(entries, cart_sets):
    """Names of cart lines whose product or set was deleted since it was rung up, taken off
    the cart. Selling the rest without a word would hand their price back as change."""
    names = []
    for box, table, have in (("cart", "products", {p["id"] for p, _ in entries}),
                             ("sets", "sets", {s["id"] for s, _ in cart_sets})):
        lines = session.get(box) or {}
        gone = [k for k in lines if to_int(k) not in have]
        for k in gone:
            row = db().execute(f"SELECT name FROM {ident(table)} WHERE id = ?", (to_int(k),)).fetchone()
            names.append(row["name"] if row else f"#{k}")
        if gone:
            session[box] = {k: v for k, v in lines.items() if k not in gone}
    return names


@app.route("/pos/checkout", methods=["POST"])
def pos_checkout():
    entries, goods_total = cart_entries()
    cart_sets, set_total = set_entries()
    if (gone := drop_gone_lines(entries, cart_sets)):
        flash("No longer in the inventory, so taken off the cart: " + ", ".join(gone)
              + ". Check the total before you finish.", "error")
        return pos_redirect(True)
    disc = cart_discounts(entries, cart_sets)
    goods_total = whole(goods_total + set_total) - disc_total(disc)
    pays = payment_lines()
    if not entries and not cart_sets:
        flash("Cart is empty.", "error")
        return pos_redirect(True)
    total, paid, vat = pay_totals(db(), pays, goods_total)
    if not pays and total > 0:
        flash("Add at least one payment (cash, card, bank transfer...).", "error")
        return pos_redirect(True)
    if paid < total:
        flash(f"Payments cover {money(paid)} of {money(total)} - "
              f"{money(total - paid)} still due.", "error")
        return pos_redirect(True)
    pm_all = payment_map()
    missing = [pm_all.get(p["method"], {}).get("label", p["method"])
               for p in pays
               if note_required(pm_all.get(p["method"]))
               and not clean_pay_note(p.get("note"))]
    if missing:
        flash("Add the required note for: " + ", ".join(sorted(set(missing)))
              + " - which leasing app or provider did the client use?", "error")
        return pos_redirect(True)
    need, cart_errors, _, shortages = cart_requirements(entries, cart_sets)
    gone = {s["id"]: missing_set_components(db(), s["id"]) for s, _ in cart_sets}
    broken = [f"{s['name']} - component missing: {', '.join(gone[s['id']])}"
              for s, _ in cart_sets if gone[s["id"]]]
    cart_errors += broken
    if cart_errors or shortages:
        if (dup := repeat_of("sale")):
            return dup
        if cart_errors:
            flash(" | ".join(cart_errors), "error")
        if shortages:
            flash("Cannot sell - out of stock: " + ", ".join(
                f"{s['name']} (needs {s['need']}, only {s['stock']} left)" for s in shortages),
                  "error")
        return pos_redirect(True)
    saved = customer_data()
    cust_phone = clean_phone(request.form.get("customer_phone")
                             if request.form.get("customer_phone") is not None
                             else saved.get("phone"))
    cust_note = clean_note(request.form.get("customer_note")
                          if request.form.get("customer_note") is not None
                          else saved.get("note"))
    conn = db()
    item_count = sum(q for _, q in entries) + sum(q for _, q in cart_sets)
    pm_map = payment_map()
    need_lines = list(need.items())
    who = actor()
    for attempt in range(3):
        # Sale id is chosen up front so the whole sale can travel in one script.
        sale_id = next_sale_id(conn)
        ref = f"SALE-{sale_id:05d}"
        stmts = checkout_statements(sale_id, ref, entries, cart_sets, need_lines, pays, pm_map,
                                    total, paid, vat, item_count, cust_phone, cust_note, who, disc)
        try:
            conn.script([once_statement("sale", sale_id)] + stmts)
            break
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            msg = str(exc)
            if "submit_tokens" in msg:
                if (dup := repeat_of("sale")):
                    return dup
                if attempt < 2:                  # the token went to a loan whose reply was lost
                    session["once"] = secrets.token_hex(12)
                    continue
            if "stock_guards" in msg:
                flash(f"Cannot complete the sale: {sold_out_culprit(db(), need, entries, cart_sets)} "
                      "was just sold out by another session. The cart is untouched - "
                      "re-check stock and try again.", "error")
            elif "sales" in msg and attempt < 2:
                continue                     # another till took this number - take the next one
            else:
                flash("Could not save the sale - the cart is untouched, try again.", "error")
            app.logger.warning("checkout aborted (sale %s): %s", ref, exc)
            return pos_redirect(True)
    end_cart()
    flash(f"Sale {ref} recorded - {money(total)}.", "ok")
    return redirect(url_for("receipt", sale_id=sale_id))


def once_statement(kind, ref_id):
    """Ties this sale/loan to the till's one-time token; a repeat of the same request fails here."""
    return ("INSERT INTO submit_tokens (token, kind, ref_id, created_at) VALUES (?, ?, ?, ?)",
            (session["once"], kind, ref_id, now_local()))


def already_recorded(kind):
    """The id of the sale/loan this session's token already produced, or None."""
    row = db().execute("SELECT ref_id FROM submit_tokens WHERE token = ? AND kind = ?",
                       (session.get("once", ""), kind)).fetchone()
    return row[0] if row else None


def end_cart(rotate=True):
    """Empty the till after a sale or loan and start a new one-time token."""
    for k, v in (("cart", {}), ("sets", {}), ("payments", []), ("vat", False), ("customer", {}), ("disc", {})):
        session[k] = v
    if rotate:
        session["once"] = secrets.token_hex(12)


def repeat_of(kind):
    """The same request came twice: show what the first one recorded instead of recording again."""
    rid = already_recorded(kind)
    if rid is None:
        return None
    end_cart()
    if kind == "sale":
        flash("This sale was already recorded - here it is.", "ok")
        return redirect(url_for("receipt", sale_id=rid))
    flash("This loan was already recorded - here it is.", "ok")
    return redirect(url_for("loan_detail", lid=rid))


def next_sale_id(conn):
    """Never hand out a number twice - not even one whose sale was deleted by an
    older build. sqlite_sequence remembers the highest id AUTOINCREMENT ever saw."""
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'sales'").fetchone()
    top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM sales").fetchone()[0]
    return max(int(seq[0]) if seq else 0, int(top or 0)) + 1


def checkout_statements(sale_id, ref, entries, cart_sets, need_lines, pays, pm_map,
                        total, paid, vat, item_count, cust_phone, cust_note, who, disc=None):
    """The whole sale as one script. Every value travels as a bound parameter."""
    stmts = []
    if need_lines:
        # One guard for the whole cart: it inserts a duplicate primary key the moment any
        # line cannot be covered by stock, which aborts the whole transaction.
        stmts.append((
            "WITH need(pid, qty) AS (VALUES " + ", ".join("(?, ?)" for _ in need_lines) + ") "
            "INSERT INTO stock_guards (id) SELECT 1 FROM need "
            "WHERE COALESCE((SELECT qty FROM products WHERE id = need.pid), -1) < need.qty",
            [v for pid, qty in need_lines for v in (pid, qty)]))
    stamp = now_local()
    disc = disc or {}
    stmts.append(("""INSERT INTO sales (id, ref, total, paid, change, item_count, vat_amount, discount,
                                        customer_phone, customer_note, n_search, created_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                  (sale_id, ref, total, paid, max(paid - total, 0), item_count, vat, disc_total(disc),
                   cust_phone or None, cust_note or None, blob_of(ref, cust_phone, cust_note),
                   stamp)))
    stmts.append(("""INSERT INTO sale_items (sale_id, product_id, name, price, qty, line_total, discount, n_name)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                  [(sale_id, p["id"], p["name"], p["price"], qty,
                    whole(p["price"] * qty) - disc.get(f"p{p['id']}", 0), disc.get(f"p{p['id']}", 0),
                    norm(p["name"])) for p, qty in entries]))
    if cart_sets:
        stmts.append(("""INSERT INTO sale_items (sale_id, product_id, set_id, name, price, qty,
                                                 line_total, discount, n_name)
                        VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?)""",
                      [(sale_id, s["id"], s["name"], s["unit_price"], qty,
                        whole(s["unit_price"] * qty) - disc.get(f"s{s['id']}", 0), disc.get(f"s{s['id']}", 0),
                        norm(s["name"])) for s, qty in cart_sets]))
    stmts += stock_moves({pid: -qty for pid, qty in need_lines}, "sale", who, stamp, sale_id=sale_id)
    pay_rows = []
    for pay in pays:
        pm = pm_map.get(pay["method"]) or {}
        note = clean_pay_note(pay.get("note"))
        pay_rows.append((sale_id, pay["method"], pay["amount"],
                         pm.get("commission_percent") or 0, pm.get("commission_mode"),
                         absorbed_of(pm, pay["amount"]) + surcharge_of(pm, pay["amount"]),
                         note or None, norm(note)))
    if pay_rows:
        stmts.append(("""INSERT INTO payments (sale_id, method, amount, commission_percent,
                                              commission_mode, commission_amount, note, n_note)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", pay_rows))
    return stmts


# ------------------------------------------------------------------- sales
SALES_PAGE = int(os.environ.get("ERP_SALES_PAGE") or 100)


def clean_day(value):
    """'2026-12-01' if it is a real date, else None."""
    value = (value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    return value if 2000 <= day.year <= 2100 else None


def next_day(day):
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


def sales_filter(src):
    """WHERE clause for the sales list and its Excel file: dates, Discounted, search words.
    Returns (where, args, q, only_disc, day_from, day_to)."""
    q = (src.get("q") or "").strip()
    only_disc = src.get("disc") == "1"
    d_from, d_to = clean_day(src.get("from")), clean_day(src.get("to"))
    d_from, d_to = d_from or d_to, d_to or d_from
    if d_from and d_to < d_from:
        d_from, d_to = d_to, d_from
    parts, args = [], []
    if only_disc:
        parts.append("discount > 0")
    if d_from:
        # created_at is shop-local 'YYYY-MM-DD HH:MM:SS' text, so a day is a plain string range
        parts.append("sales.created_at >= ? AND sales.created_at < ?")
        args += [d_from, next_day(d_to)]
    if q:
        head = ["sales.n_search"]
        for word in query_words(q):
            clause, extra = match_any(head, word)
            like = like_terms(word)
            group = (clause
                     + " OR EXISTS (SELECT 1 FROM payments pn"
                     "             WHERE pn.sale_id = sales.id"
                     "               AND pn.n_note LIKE ? ESCAPE '\\')"
                     + " OR EXISTS (SELECT 1 FROM sale_items si"
                     "             WHERE si.sale_id = sales.id"
                     "               AND si.n_name LIKE ? ESCAPE '\\')"
                     + " OR EXISTS (SELECT 1 FROM warranty_lines wl"
                     "             WHERE wl.sale_id = sales.id"
                     "               AND wl.n_serial LIKE ? ESCAPE '\\')")
            parts.append(f"({group})")
            args += extra + [like, like, like]
    return (" AND ".join(parts) or "1 = 1"), args, q, only_disc, d_from, d_to


def period_summary(where, args):
    """Money for the chosen days: real sales, refunds, and what came in by each payment type."""
    agg = db().execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(refunded), 0) AS r, COALESCE(SUM(change), 0) AS c FROM sales"
        " WHERE voided_at IS NULL AND " + where, args).fetchone()
    labels = {r["key"]: r["label"] for r in payment_rows()}
    order = {r["key"]: i for i, r in enumerate(payment_rows())}
    rows = db().execute(
        "SELECT method, COALESCE(SUM(amount), 0) AS a FROM payments WHERE sale_id IN"
        " (SELECT id FROM sales WHERE voided_at IS NULL AND " + where + ") GROUP BY method", args).fetchall()
    got = {r["method"]: whole(r["a"]) for r in rows}
    if agg["c"]:
        # over-payment comes back as cash change, so the drawer holds that much less
        got["cash"] = got.get("cash", 0) - whole(agg["c"])
    methods = sorted(({"key": k, "label": tr(labels.get(k, k)), "amount": a} for k, a in got.items() if a),
                     key=lambda m: (order.get(m["key"], 99), m["key"]))
    return {"sales": agg["n"], "refunded": whole(agg["r"]), "methods": methods}


@app.route("/sales")
def sales():
    """One page of sales at a time; count and takings are summed in SQL over every
    match, so the page stays fast and the total stays right as history grows."""
    methods = {r["key"]: r["label"] for r in payment_rows()}
    page = max(to_int(request.args.get("page")) or 1, 1)
    where, args, q, only_disc, d_from, d_to = sales_filter(request.args)
    period = period_summary(where, args) if d_from else None
    agg = db().execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN voided_at IS NULL THEN total - refunded END), 0) AS t"
        " FROM sales WHERE " + where, args).fetchone()
    count, total = agg["n"], agg["t"]
    pages = max((count + SALES_PAGE - 1) // SALES_PAGE, 1)
    page = min(page, pages)
    rows = [dict(r) for r in db().execute(
        "SELECT sales.*, (sales.refunded > 0 AND NOT EXISTS ("
        "  SELECT 1 FROM sale_items si WHERE si.sale_id = sales.id AND si.qty >"
        "  COALESCE((SELECT SUM(ri.qty) FROM refund_items ri WHERE ri.sale_item_id = si.id), 0)"
        ")) AS fully_refunded FROM sales WHERE " + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
        args + [SALES_PAGE, (page - 1) * SALES_PAGE]).fetchall()]
    split = {}
    if rows:
        slots = ",".join("?" for _ in rows)
        pays = db().execute(
            f"""SELECT sale_id, method, amount, commission_amount, commission_mode, note
                FROM payments WHERE sale_id IN ({slots}) ORDER BY id""",
            tuple(r["id"] for r in rows)).fetchall()
    else:
        pays = []
    for r in pays:
        label = tr(methods.get(r["method"], r["method"]))
        if r["commission_mode"] == "SURCHARGE" and r["commission_amount"]:
            label += tr(" (+{fee} fee)", fee=money(r["commission_amount"]))
        elif r["commission_mode"] == "ABSORBED" and r["commission_amount"]:
            label += tr(" ({fee} absorbed)", fee=money(r["commission_amount"]))
        entry = f"{label} {money(r['amount'])}"
        note = clean_pay_note(r["note"])
        if note:
            entry += f" [{note}]"
        split.setdefault(r["sale_id"], []).append(entry)
    for r in rows:
        r["split"] = ", ".join(split.get(r["id"], []))
    if (request.args.get("format") == "json" or
            request.headers.get("X-Requested-With") == "xhr"):
        return jsonify(q=q, total=whole(total), count=count, page=page, pages=pages, period=period,
                       day_from=d_from, day_to=d_to, rows=[
            {"id": r["id"], "ref": r["ref"], "created_at": r["created_at"],
             "item_count": r["item_count"], "total": whole(r["total"]),
             "split": r["split"], "customer_phone": r["customer_phone"],
             "customer_note": r["customer_note"], "voided": bool(r.get("voided_at")),
             "refunded": whole(r.get("refunded") or 0),
             "fully_refunded": bool(r.get("fully_refunded")),
             "discount": whole(r.get("discount") or 0)}
            for r in rows
        ])
    today = db().execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(total - refunded), 0) AS t FROM sales"
        " WHERE voided_at IS NULL AND created_at >= ?", (now_local()[:10],)).fetchone()
    return render_template("sales.html", sales=rows, total=total, q=q, only_disc=only_disc,
                           count=count, page=page, pages=pages, period=period,
                           day_from=d_from, day_to=d_to, today=now_local()[:10],
                           today_count=today["n"], today_total=today["t"])


@app.route("/sales/days")
def sales_days():
    """The month calendar: sales count and takings (after refunds, voided left out) per day."""
    month = request.args.get("month", "")
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        return jsonify(ok=False, error=tr("Pick a month like 2026-12.")), 400
    y, m = int(month[:4]), int(month[5:])
    end = f"{y + (m == 12):04d}-{(m % 12) + 1:02d}-01"
    rows = db().execute(
        "SELECT substr(created_at, 1, 10) AS d, COUNT(*) AS n, COALESCE(SUM(total - refunded), 0) AS t"
        " FROM sales WHERE voided_at IS NULL AND created_at >= ? AND created_at < ? GROUP BY d",
        (month + "-01", end)).fetchall()
    return jsonify(ok=True, month=month, days={r["d"]: {"n": r["n"], "t": whole(r["t"])} for r in rows})


SALES_EXPORT_HEAD = ["Sale", "Date", "Time", "Items", "Discount", "VAT", "Total", "Refunded", "Net"]
SALES_EXPORT_TAIL = ["Customer phone", "Customer note", "Status"]
ITEMS_EXPORT_HEAD = ["Sale", "Date", "Item", "Qty", "Price", "Discount", "Line total", "Status"]


def xlsx_text_only(ws):
    """Staff-typed text starting with = + - @ must never run as a formula in Excel."""
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str) and cell.value[:1] in ("=", "+", "-", "@"):
                cell.data_type = "s"


@app.route("/sales/export.xlsx", methods=["GET", "POST"])
def sales_export():
    """The sales list as Excel (admin only): same days, search and Discounted filter as on screen.
    Sheet 1 one row per sale with a column per payment type; sheet 2 one row per line sold."""
    if request.method == "POST":                 # the manager PIN was just typed: go on to the file
        return redirect(request.full_path.rstrip("?"), 303)
    from io import BytesIO
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    where, args, _, _, d_from, d_to = sales_filter(request.args)
    conn = db()
    sales_rows = conn.execute(
        "SELECT sales.*, (sales.refunded > 0 AND NOT EXISTS ("
        "  SELECT 1 FROM sale_items si WHERE si.sale_id = sales.id AND si.qty >"
        "  COALESCE((SELECT SUM(ri.qty) FROM refund_items ri WHERE ri.sale_item_id = si.id), 0)"
        ")) AS fully_refunded FROM sales WHERE " + where + " ORDER BY sales.id", args).fetchall()
    ids_sql = "SELECT id FROM sales WHERE " + where
    paid = {}
    for r in conn.execute("SELECT sale_id, method, SUM(amount) AS a FROM payments WHERE sale_id IN ("
                          + ids_sql + ") GROUP BY sale_id, method", args).fetchall():
        paid.setdefault(r["sale_id"], {})[r["method"]] = whole(r["a"])
    for s in sales_rows:
        if s["change"]:                  # change goes back in cash: the cash column is what stayed
            got = paid.setdefault(s["id"], {})
            got["cash"] = got.get("cash", 0) - whole(s["change"])
    used = {m for d in paid.values() for m in d}
    pm = [r for r in payment_rows() if r["key"] in used]
    pm += [{"key": k, "label": k} for k in sorted(used - {r["key"] for r in pm})]

    def status(s):
        if s["voided_at"]:
            return tr("Voided")
        if s["fully_refunded"]:
            return tr("Refunded")
        return tr("Part refund") if s["refunded"] else ""

    wb = Workbook()
    ws = wb.active
    ws.title = tr("Sales")[:31]
    ws.append([tr(h) for h in SALES_EXPORT_HEAD] + [tr(r["label"]) for r in pm] + [tr(h) for h in SALES_EXPORT_TAIL])
    sums = [0] * (len(SALES_EXPORT_HEAD) + len(pm))
    for s in sales_rows:
        when = s["created_at"] or ""
        void = bool(s["voided_at"])
        net = 0 if void else whole(s["total"]) - whole(s["refunded"])
        nums = [s["item_count"], whole(s["discount"] or 0), whole(s["vat_amount"] or 0), whole(s["total"]),
                whole(s["refunded"] or 0), net] + [paid.get(s["id"], {}).get(r["key"], 0) for r in pm]
        ws.append([s["ref"], when[:10], when[11:16]] + nums
                  + [s["customer_phone"], s["customer_note"], status(s)])
        if not void:
            for i, v in enumerate(nums):
                sums[3 + i] += v or 0
    ws.append([tr("Total"), None, None] + sums[3:])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    money_cols = range(5, len(SALES_EXPORT_HEAD) + len(pm) + 1)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if cell.column in money_cols:
                cell.number_format = "#,##0"
    widths = [13, 11, 7, 7, 11, 10, 12, 11, 12] + [13] * len(pm) + [14, 28, 12]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    wi = wb.create_sheet(tr("Items sold")[:31])
    wi.append([tr(h) for h in ITEMS_EXPORT_HEAD])
    for r in conn.execute(
            "SELECT s.ref, s.created_at, s.voided_at, i.name, i.qty, i.price, i.discount, i.line_total"
            " FROM sale_items i JOIN sales s ON s.id = i.sale_id WHERE i.sale_id IN (" + ids_sql + ")"
            " ORDER BY i.sale_id, i.id", args).fetchall():
        wi.append([r["ref"], (r["created_at"] or "")[:10], r["name"], r["qty"], whole(r["price"]),
                   whole(r["discount"] or 0), whole(r["line_total"]), tr("Voided") if r["voided_at"] else ""])
    for row in wi.iter_rows(min_row=2):
        for cell in row[4:7]:
            cell.number_format = "#,##0"
    for i, width in enumerate((13, 11, 36, 7, 12, 11, 12, 10), start=1):
        wi.column_dimensions[get_column_letter(i)].width = width
    for sheet in (ws, wi):
        xlsx_text_only(sheet)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    span = (d_from if d_from == d_to else f"{d_from}_{d_to}") if d_from else now_local()[:10]
    return send_file(buf, as_attachment=True, download_name=f"sales-{span}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/sales/<int:sale_id>")
def receipt(sale_id):
    conn = db()
    sale = conn.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone()
    if sale is None:
        flash("Sale not found.", "error")
        return redirect(url_for("sales"))
    items = conn.execute("SELECT * FROM sale_items WHERE sale_id = ? ORDER BY id",
                         (sale_id,)).fetchall()
    pays = conn.execute("SELECT * FROM payments WHERE sale_id = ? ORDER BY id",
                        (sale_id,)).fetchall()
    methods = {r["key"]: dict(r) for r in payment_rows()}
    commission = whole(sum(p["commission_amount"] or 0 for p in pays))
    # what the customer was actually charged then, not today's method settings
    surcharge = whole(sum(p["commission_amount"] or 0 for p in pays
                          if p["commission_mode"] == "SURCHARGE"))
    refunds = conn.execute("SELECT * FROM refunds WHERE sale_id = ? ORDER BY id", (sale_id,)).fetchall()
    returned = {r["sale_item_id"]: r["n"] for r in conn.execute(
        """SELECT ri.sale_item_id, SUM(ri.qty) AS n FROM refund_items ri
           JOIN refunds rf ON rf.id = ri.refund_id WHERE rf.sale_id = ?
           GROUP BY ri.sale_item_id""", (sale_id,)).fetchall()}
    can_refund = not sale["voided_at"] and any(it["qty"] > returned.get(it["id"], 0) for it in items)
    return render_template("receipt.html", sale=sale, items=items, pays=pays,
                           commission=commission, surcharge=surcharge,
                           vat=sale["vat_amount"] or 0, methods=methods,
                           refunds=refunds, returned=returned, can_refund=can_refund,
                           loan=loan_of_sale(db(), sale_id))


# ------------------------------------------------------------- shop settings
SETTING_DEFAULTS = {
    "shop_name": "",
    "shop_phone": "",
    "shop_web": "",
    "shop_address": "",
    "warranty_default": "0",
    "warranty_terms": """## Баталгааны нөхцөл
- Баталгаат хугацаанд үйлдвэрийн гэмтэлтэй барааг үнэгүй засварлах буюу солино.
- Хугацаа нь худалдан авсан өдрөөс эхэлж, баталгаат хуудсан дээр бичсэн хугацаагаар дуусна.
- Засварт өгөхдөө энэ хуудас болон барааг бүрэн бүтэн авчирна уу.
## Баталгаанд хамаарахгүй
- Унасан, цохигдсон, хагарсан зэрэг механик гэмтэл.
- Ус, шингэн орсон, хэт халсан эсвэл цахилгааны хүчдэлийн хэлбэлзлээс болсон гэмтэл.
- Лац, наалт, серийн дугаар нь хөндөгдсөн, өөрөө задалсан эсвэл өөр газар засуулсан бараа.
- Програм хангамж, вирус, тохиргооны асуудал.
## Засвар
- Оношилгоо, засвар ихэвчлэн 3–7 ажлын өдөр болно. Сэлбэг захиалах бол хугацаа сунаж болзошгүй.
- Хийсэн засвар бүрийг дэлгүүрийн бүртгэлд тэмдэглэнэ.""",
}
MAX_WARRANTY_MONTHS = 120


def months_of(raw):
    """'' -> None (inherit); '0'..'120' -> int; anything else -> None (callers check)."""
    raw = (raw or "").strip()
    if not raw.isdecimal():              # isdigit() also says yes to '²', which int() refuses
        return None
    n = int(raw)
    return n if 0 <= n <= MAX_WARRANTY_MONTHS else None


def bad_months(raw):
    return bool((raw or "").strip()) and months_of(raw) is None


def shop():
    cached = getattr(g, "_shop", None)
    if cached is None:
        cached = dict(SETTING_DEFAULTS)
        try:
            for r in db().execute("SELECT key, value FROM settings").fetchall():
                if r["key"] in cached:
                    cached[r["key"]] = r["value"]
        except sqlite3.OperationalError:
            pass                              # first boot before init_db finished
        g._shop = cached
    return cached


def terms_blocks(text):
    """Very small markup: '## ' heading, '- ' bullet, anything else a paragraph."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            out.append(("h", line.lstrip("#").strip()))
        elif line[:2] in ("- ", "• ", "* "):
            out.append(("li", line[2:].strip()))
        else:
            out.append(("p", line))
    return out


@app.route("/settings", methods=["GET", "POST"])
def shop_settings():
    if request.method == "POST":
        if bad_months(request.form.get("warranty_default")):
            flash("Warranty must be 0 to 120 months.", "error")
            return render_template("settings.html", s=request.form)
        conn = db()
        for key in SETTING_DEFAULTS:
            value = (request.form.get(key) or "").replace("\r\n", "\n").strip()
            if key == "warranty_default":
                value = str(months_of(value) or 0)
            elif key == "warranty_terms":
                value = value[:6000]
            else:
                value = value[:200]
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                         " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        conn.commit()
        g.pop("_shop", None)
        flash("Settings saved.", "ok")
        return redirect(url_for("shop_settings"))
    return render_template("settings.html", s=shop())


# ------------------------------------------------------------- warranty card
def tr_in(code, text, **values):
    """Translate into a given language, whatever the till is set to."""
    out = to_mn(text) if code == "mn" else text
    return out.format(**values) if values else out


def add_months(day, months):
    """'2026-11-30' + 3 -> '2027-02-28' (clamped to the month's last day)."""
    y, m, d = (int(x) for x in day[:10].split("-"))
    m0 = m - 1 + months
    y, m = y + m0 // 12, m0 % 12 + 1
    last = [31, 29 if (y % 4 == 0 and (y % 100 or y % 400 == 0)) else 28,
            31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return f"{y:04d}-{m:02d}-{min(d, last):02d}"


def warranty_card_lines(conn, sale):
    """One line per thing the customer took home: product lines as sold, sets split into
    their parts. Refunded quantities are left off. Months: what the card saved, else the
    product's, else its category's, else the shop default."""
    sale_id = sale["id"]
    items = conn.execute("SELECT * FROM sale_items WHERE sale_id = ? ORDER BY id", (sale_id,)).fetchall()
    returned = {r["sale_item_id"]: r["n"] for r in conn.execute(
        """SELECT ri.sale_item_id, SUM(ri.qty) AS n FROM refund_items ri
           JOIN refunds rf ON rf.id = ri.refund_id WHERE rf.sale_id = ?
           GROUP BY ri.sale_item_id""", (sale_id,)).fetchall()}
    set_ids = sorted({it["set_id"] for it in items if it["product_id"] is None and it["set_id"]})
    parts = {}
    if set_ids:
        marks = ",".join("?" * len(set_ids))
        for r in conn.execute(f"SELECT set_id, product_id, qty FROM set_products"
                              f" WHERE set_id IN ({marks}) ORDER BY id", set_ids).fetchall():
            parts.setdefault(r["set_id"], []).append(r)
    pids = sorted({it["product_id"] for it in items if it["product_id"]}
                  | {r["product_id"] for rows in parts.values() for r in rows})
    prods = {}
    if pids:
        marks = ",".join("?" * len(pids))
        prods = {r["id"]: r for r in conn.execute(
            f"""SELECT p.id, p.name, p.brand, p.model, p.warranty_months,
                       c.name AS category, c.warranty_months AS cat_months
                FROM products p LEFT JOIN categories c ON c.id = p.category_id
                WHERE p.id IN ({marks})""", pids).fetchall()}
    saved = {r["line_key"]: r for r in conn.execute(
        "SELECT * FROM warranty_lines WHERE sale_id = ?", (sale_id,)).fetchall()}
    default = months_of(shop().get("warranty_default")) or 0
    day = (sale["created_at"] or now_local())[:10]

    def line(key, name, prod, qty, group):
        own = saved.get(key)
        if own is not None and own["months"] is not None:
            months = own["months"]
        elif prod is not None and prod["warranty_months"] is not None:
            months = prod["warranty_months"]
        elif prod is not None and prod["cat_months"] is not None:
            months = prod["cat_months"]
        else:
            months = default
        bits = [prod["brand"], prod["model"]] if prod is not None else []
        return {"key": key, "name": name, "qty": qty, "group": group,
                "category": prod["category"] if prod is not None else None,
                "detail": " ".join(b for b in bits if b),
                "serial": (own["serial"] if own is not None else None) or "",
                "months": months, "until": add_months(day, months) if months else None}

    lines = []
    for it in items:
        left = it["qty"] - returned.get(it["id"], 0)
        if left <= 0:
            continue
        if it["product_id"] is not None:
            lines.append(line(f"i{it['id']}", it["name"], prods.get(it["product_id"]), left, None))
        elif parts.get(it["set_id"]):
            for r in parts[it["set_id"]]:
                prod = prods.get(r["product_id"])
                lines.append(line(f"i{it['id']}-p{r['product_id']}",
                                  prod["name"] if prod is not None else "?", prod, left * r["qty"], it["name"]))
        else:
            lines.append(line(f"i{it['id']}", it["name"], None, left, None))
    return lines


@app.route("/sales/<int:sale_id>/warranty", methods=["GET", "POST"])
def warranty(sale_id):
    conn = db()
    sale = conn.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone()
    if sale is None:
        flash("Sale not found.", "error")
        return redirect(url_for("sales"))
    if sale["voided_at"]:
        flash("A voided sale has no warranty card.", "error")
        return redirect(url_for("receipt", sale_id=sale_id))
    card_lang = request.values.get("lang") if request.values.get("lang") in LANGS else "mn"
    lines = warranty_card_lines(conn, sale)
    if request.method == "POST":
        rows = []
        for ln in lines:
            serial = clean_note(request.form.get("serial_" + ln["key"]))[:120]
            raw = request.form.get("months_" + ln["key"])
            if bad_months(raw):
                flash("Warranty must be 0 to 120 months.", "error")
                return redirect(url_for("warranty", sale_id=sale_id, lang=card_lang))
            rows.append((sale_id, ln["key"], serial or None, norm(serial), months_of(raw)))
        if rows:
            conn.script([("""INSERT INTO warranty_lines (sale_id, line_key, serial, n_serial, months)
                             VALUES (?, ?, ?, ?, ?)
                             ON CONFLICT(sale_id, line_key) DO UPDATE SET
                               serial = excluded.serial, n_serial = excluded.n_serial,
                               months = excluded.months""", rows)])
        if request.form.get("print"):
            return redirect(url_for("warranty", sale_id=sale_id, lang=card_lang, print=1))
        flash("Warranty card saved.", "ok")
        return redirect(url_for("warranty", sale_id=sale_id, lang=card_lang))
    seller = conn.execute("SELECT actor FROM inventory_logs WHERE sale_id = ? AND reason = 'sale'"
                          " AND actor IS NOT NULL LIMIT 1", (sale_id,)).fetchone()
    return render_template("warranty.html", sale=sale, lines=lines, card_lang=card_lang,
                           seller=seller["actor"] if seller else None,
                           c=lambda text, **v: tr_in(card_lang, text, **v),
                           shop=shop(), terms=terms_blocks(shop()["warranty_terms"]),
                           auto_print=request.args.get("print") == "1")


def stock_taken_by(conn, sale_id):
    """{product_id: qty} the sale actually took out of stock.

    The audit log is the truth: checkout writes one 'sale' row per product, sets
    already broken into their components at the quantities sold. Older builds
    deleted voided sales and reused their ids, so a 'sale voided' row may share
    this id - netting both reasons cancels those leftovers out.
    Sales older than the audit log fall back to their line items."""
    logged = conn.execute("""SELECT COUNT(*) FROM inventory_logs
                             WHERE sale_id = ? AND reason = 'sale'""", (sale_id,)).fetchone()[0]
    if logged:
        rows = conn.execute("""SELECT product_id, -SUM(delta) AS qty FROM inventory_logs
                               WHERE sale_id = ? AND reason IN ('sale', 'sale voided')
                                 AND product_id IS NOT NULL
                               GROUP BY product_id""", (sale_id,)).fetchall()
        return {r["product_id"]: r["qty"] for r in rows if r["qty"] > 0}
    taken = {}
    for it in conn.execute("SELECT product_id, set_id, qty FROM sale_items WHERE sale_id = ?",
                           (sale_id,)).fetchall():
        if it["product_id"] is not None:
            taken[it["product_id"]] = taken.get(it["product_id"], 0) + it["qty"]
        elif it["set_id"] is not None:
            for c in conn.execute("SELECT product_id, qty FROM set_products WHERE set_id = ?",
                                  (it["set_id"],)).fetchall():
                taken[c["product_id"]] = taken.get(c["product_id"], 0) + it["qty"] * c["qty"]
    return taken


@app.route("/sales/<int:sale_id>/void", methods=["POST"])
def sale_void(sale_id):
    """A void keeps the sale (marked voided, out of the totals) and returns its stock."""
    conn = db()
    sale = conn.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone()
    if sale is None:
        flash("Sale not found.", "error")
        return redirect(url_for("sales"))
    if sale["voided_at"]:
        flash(f"Sale {sale['ref']} was already voided.", "error")
        return redirect(url_for("receipt", sale_id=sale_id))
    if conn.execute("SELECT 1 FROM refunds WHERE sale_id = ? LIMIT 1", (sale_id,)).fetchone():
        flash(f"Sale {sale['ref']} already has a refund - refund the rest instead of voiding it.", "error")
        return redirect(url_for("receipt", sale_id=sale_id))
    loan = loan_of_sale(conn, sale_id)
    if loan:
        flash(f"Sale {sale['ref']} came from loan {loan['ref']} - the stall still has the goods, so it "
              "cannot be voided. Use a refund (tick restock only for goods that really came back).", "error")
        return redirect(url_for("receipt", sale_id=sale_id))
    taken = stock_taken_by(conn, sale_id)
    who, stamp = actor(), now_local()
    stmts = [
        # Two admins voiding at once: the second hits the guard and changes nothing.
        ("INSERT INTO stock_guards (id) SELECT 1 FROM sales WHERE id = ? AND (voided_at IS NOT NULL"
         " OR EXISTS (SELECT 1 FROM refunds WHERE sale_id = sales.id))", (sale_id,)),
        ("UPDATE sales SET voided_at = ?, voided_by = ? WHERE id = ?", (stamp, who, sale_id)),
    ] + stock_moves(taken, "sale voided", who, stamp, sale_id=sale_id)
    try:
        conn.script(stmts)
    except sqlite3.IntegrityError:
        flash(f"Sale {sale['ref']} was already voided.", "error")
        return redirect(url_for("receipt", sale_id=sale_id))
    flash(f"Sale {sale['ref']} voided and stock returned.", "ok")
    return redirect(url_for("receipt", sale_id=sale_id))


# ------------------------------------------------------------------ refunds
def refund_lines(conn, sale_id):
    """Each line of the sale with how many already went back and how many still can."""
    out = []
    for r in conn.execute("""SELECT si.*, COALESCE((SELECT SUM(ri.qty) FROM refund_items ri
                                                    WHERE ri.sale_item_id = si.id), 0) AS returned
                             FROM sale_items si WHERE si.sale_id = ? ORDER BY si.id""",
                          (sale_id,)).fetchall():
        d = dict(r)
        d["left"] = max(d["qty"] - d["returned"], 0)
        out.append(d)
    return out


def refund_money(sale, pays):
    """(goods, vat, refundable): what the customer can get back at most. A card
    surcharge was the provider's fee, so it is not handed back."""
    surcharge = sum(p["commission_amount"] or 0 for p in pays if p["commission_mode"] == "SURCHARGE")
    vat = sale["vat_amount"] or 0
    refundable = whole(sale["total"]) - whole(surcharge)
    return refundable - vat, vat, refundable


def refund_quote(lines, picks, sale, pays):
    """Money back for {sale_item_id: qty}. Each line pays back its price plus its share of
    the sale's VAT; the refund that empties the sale takes the exact remainder, so the
    refunds of one sale always add up to its goods + VAT, never a tögrög more or less."""
    goods, vat, refundable = refund_money(sale, pays)
    left = refundable - whole(sale["refunded"] or 0)
    per_line = {}
    for ln in lines:
        q = picks.get(ln["id"], 0)
        if q:
            base = whole(ln["line_total"] * q / ln["qty"]) if ln["qty"] else 0   # after any discount
            per_line[ln["id"]] = base + (whole(base * vat / goods) if vat and goods else 0)
    empties = all(picks.get(ln["id"], 0) >= ln["left"] for ln in lines)
    total = left if empties else min(sum(per_line.values()), left)
    return max(total, 0), per_line


@app.route("/sales/<int:sale_id>/refund", methods=["GET", "POST"])
def sale_refund(sale_id):
    conn = db()
    sale = conn.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)).fetchone()
    if sale is None:
        flash("Sale not found.", "error")
        return redirect(url_for("sales"))
    if sale["voided_at"]:
        flash(f"Sale {sale['ref']} was voided - there is nothing to refund.", "error")
        return redirect(url_for("receipt", sale_id=sale_id))
    lines = refund_lines(conn, sale_id)
    pays = conn.execute("SELECT * FROM payments WHERE sale_id = ? ORDER BY id", (sale_id,)).fetchall()
    if not any(ln["left"] for ln in lines):
        flash(f"Everything on {sale['ref']} has already been refunded.", "error")
        return redirect(url_for("receipt", sale_id=sale_id))
    methods = payment_rows()
    default_method = pays[0]["method"] if pays else (methods[0]["key"] if methods else "cash")

    def page(error=None, picks=None):
        goods, vat, refundable = refund_money(sale, pays)
        return render_template("refund.html", sale=sale, lines=lines, methods=methods,
                               method=request.form.get("method") or default_method,
                               picks=picks or {}, error=error, goods=goods, vat=vat,
                               refundable=refundable, left=refundable - whole(sale["refunded"] or 0),
                               reason=request.form.get("reason", ""),
                               # a payoff sale's goods are still at the stall: nothing to restock by default
                               restock=(request.method == "GET" and not loan_of_sale(conn, sale_id))
                                       or request.form.get("restock") == "1")

    if request.method == "GET":
        return page()

    everything = request.form.get("all") == "1"
    picks = {}
    for ln in lines:
        q = ln["left"] if everything else to_int(request.form.get(f"qty_{ln['id']}") or 0)
        if q is None or q < 0 or q > ln["left"]:
            return page(f"{ln['name']}: you can return 0 to {ln['left']}.", picks), 400
        if q:
            picks[ln["id"]] = q
    if not picks:
        return page("Pick at least one item to refund."), 400
    method = request.form.get("method") or ""
    if method not in {m["key"] for m in methods}:
        return page("Pick how the money goes back.", picks), 400
    restock = request.form.get("restock") == "1"
    reason = clean_note(request.form.get("reason"))
    amount, per_line = refund_quote(lines, picks, sale, pays)
    who, stamp = actor(), now_local()

    by_id = {ln["id"]: ln for ln in lines}
    back = {}                                         # product_id -> qty onto the shelf
    if restock:
        for lid, q in picks.items():
            ln = by_id[lid]
            if ln["product_id"] is not None:
                back[ln["product_id"]] = back.get(ln["product_id"], 0) + q
            elif ln["set_id"] is not None:
                for c in conn.execute("SELECT product_id, qty FROM set_products WHERE set_id = ?",
                                      (ln["set_id"],)).fetchall():
                    back[c["product_id"]] = back.get(c["product_id"], 0) + q * c["qty"]
    stmts = [
        # a void, or another refund of the same lines, that landed first aborts this one
        ("INSERT INTO stock_guards (id) SELECT 1 FROM sales WHERE id = ? AND voided_at IS NOT NULL",
         (sale_id,)),
        ("""INSERT INTO stock_guards (id) SELECT 1 FROM sale_items si WHERE si.id = ?
              AND si.qty < ? + COALESCE((SELECT SUM(qty) FROM refund_items WHERE sale_item_id = si.id), 0)""",
         [(lid, q) for lid, q in picks.items()]),
        ("""INSERT INTO refunds (sale_id, amount, method, restocked, reason, actor, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
         (sale_id, amount, method, 1 if restock else 0, reason or None, who, stamp)),
        ("""INSERT INTO refund_items (refund_id, sale_item_id, qty, amount)
            VALUES ((SELECT MAX(id) FROM refunds WHERE sale_id = ?), ?, ?, ?)""",
         [(sale_id, lid, q, per_line.get(lid, 0)) for lid, q in picks.items()]),
        ("UPDATE sales SET refunded = refunded + ? WHERE id = ?", (amount, sale_id)),
    ] + stock_moves(back, "refund", who, stamp, sale_id=sale_id)
    try:
        conn.script(stmts)
    except sqlite3.IntegrityError:
        flash("Someone changed this sale at the same moment - nothing was refunded. Check it and try again.",
              "error")
        return redirect(url_for("receipt", sale_id=sale_id))
    label = {m["key"]: m["label"] for m in methods}.get(method, method)
    flash(f"Refunded {money(amount)} by {label}"
          + (" - items are back in stock." if back else "."), "ok")
    return redirect(url_for("receipt", sale_id=sale_id))


# ------------------------------------------------------------------ loans
def stall_rows(active_only=False):
    """Stalls with what each still owes across its open loans."""
    sql = """SELECT s.*, COALESCE((SELECT SUM(l.total - l.returned_amount - l.repaid) FROM loans l
                                   WHERE l.stall_id = s.id AND l.status = 'open'), 0) AS open_balance
             FROM stalls s"""
    if active_only:
        sql += " WHERE s.active = 1"
    return [dict(r) for r in db().execute(sql + " ORDER BY s.active DESC, s.name").fetchall()]


def stall_form():
    f = request.form
    return ((f.get("name") or "").strip()[:80], (f.get("contact") or "").strip()[:80] or None,
            (f.get("note") or "").strip()[:200] or None)


_STALL_CACHE = {"at": 0.0, "rows": None}
STALL_CACHE_SECONDS = 60


def lend_stalls():
    """Stalls the till may lend to: active ones, name order. Every cart tap re-renders the
    lend panel, so the list is kept for a minute instead of costing a Turso round trip per
    tap; editing a stall clears it (other server instances catch up within the minute)."""
    now = time.time()
    if _STALL_CACHE["rows"] is None or now - _STALL_CACHE["at"] > STALL_CACHE_SECONDS:
        _STALL_CACHE["rows"] = [dict(r) for r in db().execute(
            "SELECT id, name FROM stalls WHERE active = 1 ORDER BY name").fetchall()]
        _STALL_CACHE["at"] = now
    return _STALL_CACHE["rows"]


def loan_of_sale(conn, sale_id):
    """The loan a sale was made from (its payoff), or None."""
    row = conn.execute("SELECT id, ref FROM loans WHERE sale_id = ?", (sale_id,)).fetchone()
    return dict(row) if row else None


def next_loan_id(conn):
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'loans'").fetchone()
    top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM loans").fetchone()[0]
    return max(int(seq[0]) if seq else 0, int(top or 0)) + 1


def valid_date(text):
    """'YYYY-MM-DD' or None; anything else is a ValueError."""
    text = (text or "").strip()
    if not text:
        return None
    return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")


def loan_lines(entries, cart_sets, form):
    """Cart lines at the price agreed with the stall: price_p<pid> / price_s<sid>,
    whole tögrög from 0 up to retail; empty means retail. Returns (lines, error)."""
    lines = []
    for kind, row, qty, retail in ([("p", p, q, whole(p["price"])) for p, q in entries]
                                   + [("s", s, q, whole(s["unit_price"])) for s, q in cart_sets]):
        raw = (form.get(f"price_{kind}{row['id']}") or "").strip().replace(",", "").replace(" ", "")
        price = retail if raw == "" else to_int(raw)
        if price is None or price < 0 or price > retail:
            return None, f"Price for {row['name']} must be a whole amount from 0 to {money(retail)}."
        lines.append({"product_id": row["id"] if kind == "p" else None,
                      "set_id": row["id"] if kind == "s" else None,
                      "name": row["name"], "retail": retail, "price": price, "qty": qty})
    return lines, None


def lend_statements(loan_id, ref, stall_id, lines, need_lines, note, who):
    """The whole handover as one script: guard, loan, lines, stock log, stock."""
    stamp = now_local()
    total = sum(ln["price"] * ln["qty"] for ln in lines)
    stmts = []
    if need_lines:
        stmts.append((
            "WITH need(pid, qty) AS (VALUES " + ", ".join("(?, ?)" for _ in need_lines) + ") "
            "INSERT INTO stock_guards (id) SELECT 1 FROM need "
            "WHERE COALESCE((SELECT qty FROM products WHERE id = need.pid), -1) < need.qty",
            [v for pid, qty in need_lines for v in (pid, qty)]))
    stmts.append(("""INSERT INTO loans (id, ref, stall_id, total, note, actor, created_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?)""",
                  (loan_id, ref, stall_id, total, note or None, who, stamp)))
    stmts.append(("""INSERT INTO loan_items (loan_id, product_id, set_id, name, retail, price, qty,
                                            line_total, n_name)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                  [(loan_id, ln["product_id"], ln["set_id"], ln["name"], ln["retail"], ln["price"],
                    ln["qty"], ln["price"] * ln["qty"], norm(ln["name"])) for ln in lines]))
    stmts += stock_moves({pid: -qty for pid, qty in need_lines}, "loan", who, stamp, loan_id=loan_id)
    return stmts


@app.route("/pos/lend", methods=["POST"])
def pos_lend():
    """Hand the cart to a stall on loan: stock leaves now, no sale until it is paid off."""
    entries, _ = cart_entries()
    cart_sets, _ = set_entries()
    if (gone := drop_gone_lines(entries, cart_sets)):
        flash("No longer in the inventory, so taken off the cart: " + ", ".join(gone)
              + ". Check the total before you finish.", "error")
        return pos_redirect()
    if not entries and not cart_sets:
        flash("Cart is empty.", "error")
        return pos_redirect()
    if payment_lines():
        flash("Remove the payments first - goods on loan are paid later, on the loan page.", "error")
        return pos_redirect()
    stall_id = to_int(request.form.get("stall_id"))
    stall = db().execute("SELECT id, name FROM stalls WHERE id = ? AND active = 1",
                         (stall_id,)).fetchone() if stall_id else None
    if stall is None:
        flash("Pick the stall that takes the goods.", "error")
        return pos_redirect()
    lines, err = loan_lines(entries, cart_sets, request.form)
    if err:
        flash(err, "error")
        return pos_redirect()
    if not sum(ln["price"] * ln["qty"] for ln in lines):
        flash("A loan worth 0 is not a loan - give at least one item a price.", "error")
        return pos_redirect()
    need, cart_errors, _, shortages = cart_requirements(entries, cart_sets)
    cart_errors += [f"{s['name']} - component missing: {', '.join(gone)}"
                    for s, _ in cart_sets if (gone := missing_set_components(db(), s["id"]))]
    if cart_errors or shortages:
        if (dup := repeat_of("loan")):
            return dup
        if cart_errors:
            flash(" | ".join(cart_errors), "error")
        if shortages:
            flash("Cannot lend - out of stock: " + ", ".join(
                f"{s['name']} (needs {s['need']}, only {s['stock']} left)" for s in shortages), "error")
        return pos_redirect()
    note = clean_note(request.form.get("note"))
    conn = db()
    who = actor()
    for attempt in range(3):
        loan_id = next_loan_id(conn)
        ref = f"LOAN-{loan_id:05d}"
        try:
            conn.script([once_statement("loan", loan_id)]
                        + lend_statements(loan_id, ref, stall["id"], lines, list(need.items()), note, who))
            break
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            if "submit_tokens" in str(exc):
                if (dup := repeat_of("loan")):
                    return dup
                if attempt < 2:                  # the token went to a sale whose reply was lost
                    session["once"] = secrets.token_hex(12)
                    continue
            if "stock_guards" in str(exc):
                flash(f"Cannot lend: {sold_out_culprit(db(), need, entries, cart_sets)} was just sold "
                      "out by another session. The cart is untouched - re-check stock and try again.",
                      "error")
            elif "loans" in str(exc) and attempt < 2:
                continue
            else:
                flash("Could not save the loan - the cart is untouched, try again.", "error")
            app.logger.warning("lend aborted (%s): %s", ref, exc)
            return pos_redirect()
    end_cart()
    total = sum(ln["price"] * ln["qty"] for ln in lines)
    flash(f"Loan {ref} given to {stall['name']} - {money(total)}.", "ok")
    return redirect(url_for("loan_detail", lid=loan_id))


# Optimistic check: the balance must still be exactly what this request read. Anything
# that landed in between (a second till, a double click) aborts the whole script, so two
# partial payments can never jointly clear a loan without one of them closing it.
LOAN_GUARD = ("INSERT INTO stock_guards (id) SELECT 1 FROM loans WHERE id = ?"
              " AND (status <> 'open' OR total - returned_amount - repaid <> ?)")


def repay_methods():
    """How a stall can pay: the till's methods minus note-only ones such as leasing."""
    return [r for r in payment_rows(active_only=True) if not r["requires_note"]]


def loan_balance(loan):
    return whole(loan["total"]) - whole(loan["returned_amount"]) - whole(loan["repaid"])


def loan_or_404(lid):
    row = db().execute("""SELECT l.*, s.name AS stall, s.contact AS stall_contact FROM loans l
                          JOIN stalls s ON s.id = l.stall_id WHERE l.id = ?""", (lid,)).fetchone()
    if row is None:
        abort(404)
    d = dict(row)
    d["balance"] = loan_balance(d)
    return d


def loan_item_rows(conn, lid):
    out = []
    for r in conn.execute("SELECT * FROM loan_items WHERE loan_id = ? ORDER BY id", (lid,)).fetchall():
        d = dict(r)
        d["left"] = d["qty"] - d["returned_qty"]
        out.append(d)
    return out


def payoff_statements(conn, loan, pays, kept, who, stamp):
    """Close a loan whose balance is now 0. pays: [(method, amount)] - every repayment,
    the one being recorded included; kept: [(loan_item, qty)] the stall keeps.

    The stall keeps goods -> one ordinary sale, dated now, carrying those lines and the
    repayments as its payments. Stock already left at handover, so none moves here.
    Card fees on a repayment are the shop's cost (the stall owes exactly the loan), so
    they are recorded as absorbed. Returns (sale_id or None, statements)."""
    if not kept:                     # everything came back and nothing was owed: no sale
        return None, [("UPDATE loans SET status = 'cancelled', closed_at = ? WHERE id = ?",
                       (stamp, loan["id"]))]
    sale_id = next_sale_id(conn)
    ref = f"SALE-{sale_id:05d}"
    total = sum(it["price"] * q for it, q in kept)
    note = f"Дотоод зээл {loan['ref']} · {loan['stall']}"
    pm_map = payment_map()
    stmts = [
        ("""INSERT INTO sales (id, ref, total, paid, change, item_count, vat_amount, customer_note,
                               n_search, created_at)
            VALUES (?, ?, ?, ?, 0, ?, 0, ?, ?, ?)""",
         (sale_id, ref, total, total, sum(q for _, q in kept), note, blob_of(ref, note), stamp)),
        ("""INSERT INTO sale_items (sale_id, product_id, set_id, name, price, qty, line_total, n_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
         [(sale_id, it["product_id"], it["set_id"], it["name"], it["price"], q, it["price"] * q,
           norm(it["name"])) for it, q in kept]),
    ]
    rows = []
    for method, amount in pays:
        pct = (pm_map.get(method) or {}).get("commission_percent") or 0
        rows.append((sale_id, method, amount, pct, "ABSORBED", whole(amount * pct / 100.0), None, ""))
    if rows:
        stmts.append(("""INSERT INTO payments (sale_id, method, amount, commission_percent,
                                              commission_mode, commission_amount, note, n_note)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", rows))
    stmts.append(("UPDATE loans SET status = 'paid', sale_id = ?, closed_at = ? WHERE id = ?",
                  (sale_id, stamp, loan["id"])))
    return sale_id, stmts


def run_loan_script(build):
    """build(conn) -> statements. Retries when a parallel checkout took the sale number;
    False when the loan guard fired (changed under us) or the write failed."""
    conn = db()
    for attempt in range(3):
        try:
            conn.script(build(conn))
            return True
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            if "sales" in str(exc) and "stock_guards" not in str(exc) and attempt < 2:
                continue
            app.logger.warning("loan change aborted: %s", exc)
            return False
    return False


@app.route("/loans")
def loans():
    tab = "closed" if request.args.get("tab") == "closed" else "open"
    where = "l.status = 'open'" if tab == "open" else "l.status <> 'open'"
    rows = []
    for r in db().execute(f"""SELECT l.*, s.name AS stall FROM loans l JOIN stalls s ON s.id = l.stall_id
                              WHERE {where} ORDER BY l.id DESC LIMIT 500""").fetchall():
        d = dict(r)
        d["balance"] = loan_balance(d)
        rows.append(d)
    outstanding = db().execute("""SELECT COALESCE(SUM(total - returned_amount - repaid), 0) FROM loans
                                  WHERE status = 'open'""").fetchone()[0]
    return render_template("loans.html", loans=rows, tab=tab, outstanding=outstanding)


@app.route("/loans/<int:lid>")
def loan_detail(lid):
    loan = loan_or_404(lid)
    conn = db()
    # one history: payments (by the date the stall paid) and returns, oldest first
    history = [{"day": p["paid_on"], "at": p["created_at"], "kind": "pay", "method": p["method"],
                "amount": p["amount"], "note": p["note"], "who": p["actor"]}
               for p in conn.execute("SELECT * FROM loan_payments WHERE loan_id = ?", (lid,)).fetchall()]
    history += [{"day": r["created_at"][:10], "at": r["created_at"], "kind": "return", "name": r["name"],
                 "qty": r["qty"], "amount": r["amount"], "who": r["actor"]}
                for r in conn.execute("""SELECT r.*, i.name FROM loan_returns r JOIN loan_items i
                                         ON i.id = r.loan_item_id WHERE r.loan_id = ?""", (lid,)).fetchall()]
    history.sort(key=lambda h: (h["day"], h["at"]))
    return render_template("loan_detail.html", loan=loan, items=loan_item_rows(conn, lid),
                           history=history, pay_methods=repay_methods(), today=now_local()[:10])


@app.route("/loans/<int:lid>/pay", methods=["POST"])
def loan_pay(lid):
    loan = loan_or_404(lid)
    back = redirect(url_for("loan_detail", lid=lid))
    if loan["status"] != "open":
        flash("This loan is closed - it takes no more payments.", "error")
        return back
    amount = to_int((request.form.get("amount") or "").replace(",", "").replace(" ", ""))
    if amount is None or amount <= 0 or amount > loan["balance"]:
        flash(f"Amount must be a whole number from 1 to {money(loan['balance'])}.", "error")
        return back
    method = request.form.get("method") or ""
    if method not in {r["key"] for r in repay_methods()}:
        flash("Pick how the stall paid.", "error")
        return back
    try:
        paid_on = valid_date(request.form.get("paid_on")) or now_local()[:10]
    except ValueError:
        flash("Payment date must be a date like 2026-12-31.", "error")
        return back
    if paid_on > now_local()[:10]:
        flash("Payment date cannot be in the future.", "error")
        return back
    note = clean_note(request.form.get("note"))
    who, stamp = actor(), now_local()
    closes = amount == loan["balance"]
    sale_ref = {}

    def build(conn):
        stmts = [(LOAN_GUARD, (lid, loan["balance"])),
                 ("""INSERT INTO loan_payments (loan_id, method, amount, paid_on, note, actor, created_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?)""", (lid, method, amount, paid_on, note or None, who, stamp)),
                 ("UPDATE loans SET repaid = repaid + ? WHERE id = ?", (amount, lid))]
        if closes:
            pays = [(p["method"], p["amount"]) for p in conn.execute(
                "SELECT method, amount FROM loan_payments WHERE loan_id = ? ORDER BY paid_on, id",
                (lid,)).fetchall()] + [(method, amount)]
            kept = [(it, it["left"]) for it in loan_item_rows(conn, lid) if it["left"] > 0]
            sale_ref["id"], more = payoff_statements(conn, loan, pays, kept, who, stamp)
            stmts += more
        return stmts

    if not run_loan_script(build):
        flash("Someone changed this loan at the same moment - nothing was recorded. Check it and try again.",
              "error")
        return back
    if closes:
        flash(f"Loan {loan['ref']} is paid off - recorded as a sale.", "ok")
    else:
        flash(f"Payment of {money(amount)} recorded - {money(loan['balance'] - amount)} still owed.", "ok")
    return back


@app.route("/loans/stalls")
def stalls():
    return render_template("stalls.html", stalls=stall_rows(active_only=True))


@app.route("/loans/stalls/new", methods=["POST"])
def stall_new():
    name, contact, note = stall_form()
    if not name:
        flash("Stall name is required.", "error")
        return redirect(url_for("stalls"))
    try:
        # a deleted stall that had loans is only hidden: its name comes back to life instead
        # of colliding with it
        back = db().execute("UPDATE stalls SET active = 1, contact = ?, note = ? WHERE name = ? AND active = 0",
                            (contact, note, name))
        if not back.rowcount:
            db().execute("INSERT INTO stalls (name, contact, note, created_at) VALUES (?, ?, ?, ?)",
                         (name, contact, note, now_local()))
        db().commit()
        _STALL_CACHE["rows"] = None
        flash("Stall added.", "ok")
    except sqlite3.IntegrityError:
        db().rollback()
        flash("A stall with that name already exists.", "error")
    return redirect(url_for("stalls"))


@app.route("/loans/stalls/<int:sid>", methods=["POST"])
def stall_update(sid):
    name, contact, note = stall_form()
    if not name:
        flash("Stall name is required.", "error")
        return redirect(url_for("stalls"))
    try:
        db().execute("UPDATE stalls SET name = ?, contact = ?, note = ? WHERE id = ?",
                     (name, contact, note, sid))
        db().commit()
        _STALL_CACHE["rows"] = None
        flash("Stall saved.", "ok")
    except sqlite3.IntegrityError:
        db().rollback()
        flash("A stall with that name already exists.", "error")
    return redirect(url_for("stalls"))


@app.route("/loans/stalls/<int:sid>/delete", methods=["POST"])
def stall_delete(sid):
    """No loans ever: gone. Past loans only: hidden, so those loans keep the stall's name.
    An open loan: refused until it is paid off, returned or cancelled."""
    conn = db()
    if conn.execute("SELECT 1 FROM loans WHERE stall_id = ? AND status = 'open' LIMIT 1", (sid,)).fetchone():
        flash("This stall still has an open loan - settle it before deleting the stall.", "error")
        return redirect(url_for("stalls"))
    # the NOT EXISTS guards make each statement safe against a lend landing in between
    gone = conn.execute("DELETE FROM stalls WHERE id = ? AND NOT EXISTS (SELECT 1 FROM loans WHERE stall_id = ?)",
                        (sid, sid)).rowcount
    if not gone:
        conn.execute("UPDATE stalls SET active = 0 WHERE id = ? AND NOT EXISTS"
                     " (SELECT 1 FROM loans WHERE stall_id = ? AND status = 'open')", (sid, sid))
    conn.commit()
    _STALL_CACHE["rows"] = None
    flash("Stall deleted.", "ok")
    return redirect(url_for("stalls"))


def loan_parts(conn, picks):
    """{product_id: qty} for [(loan_item, qty)] - sets broken into their parts."""
    back = {}
    for it, q in picks:
        if q <= 0:
            continue
        if it["product_id"] is not None:
            back[it["product_id"]] = back.get(it["product_id"], 0) + q
        elif it["set_id"] is not None:
            for c in conn.execute("SELECT product_id, qty FROM set_products WHERE set_id = ?",
                                  (it["set_id"],)).fetchall():
                back[c["product_id"]] = back.get(c["product_id"], 0) + q * c["qty"]
    return back


@app.route("/loans/<int:lid>/return", methods=["POST"])
def loan_return(lid):
    """The stall hands back goods it could not sell: stock goes back, the debt drops."""
    loan = loan_or_404(lid)
    back_to = redirect(url_for("loan_detail", lid=lid))
    if loan["status"] != "open":
        flash("This loan is closed.", "error")
        return back_to
    conn = db()
    items = loan_item_rows(conn, lid)
    picks = []
    for it in items:
        raw = (request.form.get(f"ret_{it['id']}") or "").strip()
        q = to_int(raw) if raw else 0
        if q is None or q < 0 or q > it["left"]:
            flash(f"{it['name']}: return 0 to {it['left']}.", "error")
            return back_to
        if q:
            picks.append((it, q))
    if not picks:
        flash("Pick what the stall is bringing back.", "error")
        return back_to
    amount = sum(it["price"] * q for it, q in picks)
    if amount > loan["balance"]:
        flash(f"The stall has already paid for more than it would keep - it can bring back goods worth "
              f"{money(loan['balance'])} at most.", "error")
        return back_to
    who, stamp = actor(), now_local()
    closes = amount == loan["balance"]

    def build(conn):
        stmts = [(LOAN_GUARD, (lid, loan["balance"])),
                 ("INSERT INTO stock_guards (id) SELECT 1 FROM loan_items WHERE id = ? AND qty - returned_qty < ?",
                  [(it["id"], q) for it, q in picks]),
                 ("""INSERT INTO loan_returns (loan_id, loan_item_id, qty, amount, actor, created_at)
                     VALUES (?, ?, ?, ?, ?, ?)""",
                  [(lid, it["id"], q, it["price"] * q, who, stamp) for it, q in picks]),
                 ("UPDATE loan_items SET returned_qty = returned_qty + ? WHERE id = ?",
                  [(q, it["id"]) for it, q in picks]),
                 ("UPDATE loans SET returned_amount = returned_amount + ? WHERE id = ?", (amount, lid))]
        stmts += stock_moves(loan_parts(conn, picks), "loan return", who, stamp, loan_id=lid)
        if closes:
            taken = dict((it["id"], q) for it, q in picks)
            kept = [(it, it["left"] - taken.get(it["id"], 0)) for it in items
                    if it["left"] - taken.get(it["id"], 0) > 0]
            pays = [(p["method"], p["amount"]) for p in conn.execute(
                "SELECT method, amount FROM loan_payments WHERE loan_id = ? ORDER BY paid_on, id",
                (lid,)).fetchall()]
            stmts += payoff_statements(conn, loan, pays, kept, who, stamp)[1]
        return stmts

    if not run_loan_script(build):
        flash("Someone changed this loan at the same moment - nothing was recorded. Check it and try again.",
              "error")
        return back_to
    flash(f"Returned goods worth {money(amount)} - they are back in stock.", "ok")
    return back_to


def loan_cancel_guard_sql():
    """Aborts the cancel if the loan moved since it was read - including a return of a
    0-priced line, which changes no amount, only returned_qty."""
    return ("INSERT INTO stock_guards (id) SELECT 1 FROM loans WHERE id = ?"
            " AND (status <> 'open' OR repaid > 0 OR returned_amount <> ?"
            "      OR (SELECT COALESCE(SUM(returned_qty), 0) FROM loan_items WHERE loan_id = ?) <> ?)")


@app.route("/loans/<int:lid>/cancel", methods=["POST"])
def loan_cancel(lid):
    """Undo a loan nobody has paid on yet: every item still out goes back to stock."""
    loan = loan_or_404(lid)
    back_to = redirect(url_for("loan_detail", lid=lid))
    if loan["status"] != "open" or loan["repaid"]:
        flash("Only an open loan with no payments can be cancelled - take the goods back as a return instead.",
              "error")
        return back_to
    conn = db()
    who, stamp = actor(), now_local()
    back = loan_parts(conn, [(it, it["left"]) for it in loan_item_rows(conn, lid)])
    items = loan_item_rows(conn, lid)
    stmts = [(loan_cancel_guard_sql(), (lid, loan["returned_amount"], lid, sum(it["returned_qty"] for it in items))),
             ("UPDATE loans SET status = 'cancelled', closed_at = ? WHERE id = ?", (stamp, lid))]
    stmts += stock_moves(back, "loan cancelled", who, stamp, loan_id=lid)
    if not run_loan_script(lambda c: stmts):
        flash("Someone changed this loan at the same moment - nothing was recorded. Check it and try again.",
              "error")
        return back_to
    flash(f"Loan {loan['ref']} cancelled - the goods are back in stock.", "ok")
    return back_to


# -------------------------------------------------- template globals
@app.context_processor
def erp_globals():
    # looked up only when a template really uses it: most pages show no payments
    return {"PAY_METHODS": LocalProxy(lambda: {r["key"]: tr(r["label"]) for r in payment_rows()})}


def stored_secret_key():
    """The key that signs session cookies when ERP_SECRET_KEY is not set: made once, kept in the
    database. A new one per start would log everyone out, and empty their carts, on every restart
    - and on Vercel, which runs several copies, at random."""
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'secret_key'").fetchone()
        if row is None:
            conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('secret_key', ?)", (secrets.token_hex(32),))
            conn.commit()
            row = conn.execute("SELECT value FROM meta WHERE key = 'secret_key'").fetchone()
        return row["value"]
    finally:
        conn.close()


init_db()
if not app.secret_key:
    app.secret_key = stored_secret_key()

if __name__ == "__main__":
    app.run(host=os.environ.get("ERP_HOST", "127.0.0.1"),
            port=int(os.environ.get("ERP_PORT", "5000")), debug=DEBUG_MODE)
