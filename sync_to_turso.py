"""Copy a local ERP database into the hosted Turso database (ids kept, safe to re-run).

    python3 sync_to_turso.py --dry-run                  see what would be copied; no rows are written
                                                        (an empty target still gets its tables made)
    python3 sync_to_turso.py                            copy erp.db (or $ERP_DB) into Turso
    python3 sync_to_turso.py --source shop.db           copy another file, e.g. a customer's
    python3 sync_to_turso.py --target rehearsal.db      copy into a local file instead of Turso

Turso comes from TURSO_URL / TURSO_TOKEN (.env). Only rows that are missing on the
target are added: a row whose id (or unique name) is already there is left alone and
counted as "already there", so running it twice never duplicates anything.

Every data table is copied - products, categories, sets, sales and their lines,
payments, refunds, warranty serials, stalls and loans, users, settings - in an order
that puts each table after the ones it points at. Only bookkeeping tables are skipped.
"""
import argparse
import os
import sqlite3
import sys

import app

# Bookkeeping, not shop data: schema version, login lockouts, stock guard, double-submit tokens.
SKIP = {"meta", "login_throttle", "stock_guards", "submit_tokens", "sqlite_sequence", "shifts"}


def open_sqlite(path):
    raw = sqlite3.connect(str(path))
    raw.row_factory = sqlite3.Row
    conn = app.DB(raw)
    conn.execute("PRAGMA foreign_keys = ON")       # behave like Turso, which enforces them
    return conn


def data_tables(local):
    """Every shop table, each one after the tables its foreign keys point at."""
    names = [r[0] for r in local.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall()]
    names = [n for n in names if n not in SKIP and not n.startswith("sqlite_")]
    deps = {n: {fk["table"] for fk in local.execute(f"PRAGMA foreign_key_list({n})").fetchall()
                if fk["table"] in names and fk["table"] != n} for n in names}
    ordered = []
    while deps:
        ready = sorted(n for n, d in deps.items() if not d - set(ordered))
        if not ready:                               # a cycle - should never happen
            ready = sorted(deps)
        for n in ready:
            ordered.append(n)
            del deps[n]
    return ordered


def columns(conn, table):
    # lower(): libsql lists a column called key as KEY, and a name that does not match is left out
    return [r["name"].lower() for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def parents(local, table, tables):
    """(column, ids that exist locally) for each FK - rows pointing at deleted parents are dropped."""
    out = []
    for fk in local.execute(f"PRAGMA foreign_key_list({table})").fetchall():
        parent, col, pcol = fk["table"], fk["from"], fk["to"] or "id"
        if parent not in tables:
            continue
        ids = {r[0] for r in local.execute(f"SELECT {pcol} FROM {parent}").fetchall()}
        out.append((col, ids))
    return out


def bump_sequence(target, table, max_id):
    try:
        # only ever raise it - lowering it would hand out ids (sale numbers) again
        target.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = ?", (max_id, table))
    except Exception as exc:
        print(f"  sequence bump skipped for {table}: {exc}")


def copy(local, target):
    """Add the missing rows table by table. Returns {table: (added, already_there, dropped)}."""
    tables = data_tables(local)
    report = {}
    for table in tables:
        target_cols = columns(target, table)
        if not target_cols:
            print(f"{table}: not on the target - skipped")
            continue
        cols = [c for c in columns(local, table) if c in target_cols]
        rows = local.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
        fks = [(c, ids) for c, ids in parents(local, table, tables) if c in cols]   # old columns the target lacks are not copied
        kept = [r for r in rows if all(r[c] is None or r[c] in ids for c, ids in fks)]
        dropped = len(rows) - len(kept)
        before = target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if kept:
            target.executemany(
                f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [tuple(r) for r in kept])
        added = target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] - before
        report[table] = (added, len(kept) - added, dropped)
        line = f"{table}: {added} added"
        if len(kept) - added:
            line += f", {len(kept) - added} already there (left as they are)"
        if dropped:
            line += f", {dropped} dropped (point at rows that were deleted)"
        if rows:
            print(line)
        if "id" in cols and rows:
            bump_sequence(target, table, max(r["id"] for r in rows))
    return report


def settings_differences(local, target):
    """Settings the target already has with a different value - copying never overwrites them."""
    try:
        mine = {r["key"]: r["value"] for r in local.execute("SELECT key, value FROM settings").fetchall()}
        theirs = {r["key"]: r["value"] for r in target.execute("SELECT key, value FROM settings").fetchall()}
    except Exception:
        return []
    return sorted(k for k in mine if k in theirs and theirs[k] != mine[k])


def replace_first_admin(local, target):
    """A brand-new hosted database makes its own 'admin' on first start. If nothing has
    happened there yet, let the source's accounts take its place, so the shop keeps
    the logins (and passwords) it already uses."""
    if not local.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        return
    users = target.execute("SELECT id, last_login FROM users").fetchall()
    busy = any(target.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in ("products", "sales"))
    if len(users) == 1 and not users[0]["last_login"] and not busy:
        target.execute("DELETE FROM users WHERE id = ?", (users[0]["id"],))
        print("users: the new database's starting admin was replaced by the source's accounts")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Copy a local ERP database into Turso.")
    ap.add_argument("--source", default=str(app.DB_PATH), help="local database file (default: %(default)s)")
    ap.add_argument("--target", help="copy into this local file instead of Turso (a rehearsal)")
    ap.add_argument("--dry-run", action="store_true", help="show what would be copied, then undo it (an empty target still gets its tables)")
    ap.add_argument("--yes", action="store_true", help="do not ask before writing to Turso")
    args = ap.parse_args(argv)

    if not os.path.exists(args.source):
        raise SystemExit(f"Source database not found: {args.source}")
    if args.target:
        if os.path.abspath(args.target) == os.path.abspath(args.source):
            raise SystemExit("Source and target are the same file.")
        target, where = open_sqlite(args.target), args.target
    else:
        if not app.TURSO_URL:
            raise SystemExit("TURSO_URL is not set - put it in .env, or use --target FILE.")
        target, where = app.connect(), "Turso " + app.TURSO_URL
    # Work on a copy: bringing an old file up to the current schema must never touch the original.
    import atexit
    import tempfile
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    atexit.register(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
    src = sqlite3.connect(str(args.source))
    dst = sqlite3.connect(tmp.name)
    src.backup(dst)                     # consistent even if the shop is writing to it right now
    src.close()
    dst.close()
    local = open_sqlite(tmp.name)

    print(f"From: {args.source}\nTo:   {where}" + ("\n(dry run - nothing will be kept)" if args.dry_run else ""))
    if not args.target and not args.dry_run and not args.yes:
        if input("Write into this hosted database? Type yes: ").strip().lower() != "yes":
            raise SystemExit("Stopped - nothing written.")

    app.init_db(local)                 # bring the copy up to the current schema first
    app.init_db(target)
    target.execute("BEGIN")
    try:
        replace_first_admin(local, target)
        report = copy(local, target)
        diff = settings_differences(local, target)
    except Exception:
        target.rollback()
        raise
    if args.dry_run:
        target.rollback()
    else:
        target.commit()

    added = sum(a for a, _, _ in report.values())
    kept = sum(k for _, k, _ in report.values())
    print(f"\n{'Would add' if args.dry_run else 'Added'} {added} row(s); {kept} already there.")
    if kept and report.get("users", (0, 0, 0))[1]:
        print("Note: some user accounts already existed on the target (usually the first 'admin'),"
              " so their passwords there are unchanged.")
    if diff:
        print("Note: these settings differ and were NOT overwritten on the target: " + ", ".join(diff))
    target.close()
    local.close()
    return report


if __name__ == "__main__":
    main(sys.argv[1:])
