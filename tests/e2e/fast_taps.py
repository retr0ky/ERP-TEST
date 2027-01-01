"""Fast taps on a slow connection, in a real browser. Not part of pytest.

The cart lives in the session cookie, so two till requests in flight at once would each
answer with a cart that misses the other's item. This starts its own server on a throwaway
database, adds 300 ms to every request, and taps like a cashier in a hurry.

    pip install playwright && playwright install chromium       (or set CHROME=/path/to/chrome)
    python3 tests/e2e/fast_taps.py
"""
import os
import pathlib
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parents[2]
DELAY = 300
DB = os.path.join(tempfile.mkdtemp(), "taps.db")
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    PORT = s.getsockname()[1]
SERVER = f"""
import sys, time
sys.path.insert(0, {str(ROOT)!r})
import app as A
from flask import request
assert not A.TURSO_URL, "refusing to run against the hosted database"
@A.app.before_request
def slow():
    if request.endpoint != "static":
        time.sleep({DELAY} / 1000)
A.app.run(port={PORT}, threaded=True)
"""
env = dict(os.environ, ERP_DB=DB, ERP_ADMIN_PASSWORD="adminpass", ERP_SECRET_KEY="x" * 32, ERP_PUBLIC="",
           TURSO_URL="", TURSO_TOKEN="", TURSO_DATABASE_URL="", TURSO_AUTH_TOKEN="")
server = subprocess.Popen([sys.executable, "-c", SERVER], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + f" | {extra}")
    if not cond:
        fails.append(label)


try:
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", PORT), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    conn = sqlite3.connect(DB)
    cat = conn.execute("INSERT INTO categories (name) VALUES ('Parts')").lastrowid
    NAMES = ["CPU", "GPU", "RAM", "SSD", "PSU", "Case"]
    for n in NAMES:
        conn.execute("INSERT INTO products (name, price, qty, category_id, active, n_search) VALUES (?, 100000, 99, ?, 1, ?)",
                     (n, cat, n.lower()))
    conn.commit()
    conn.close()
    base = f"http://127.0.0.1:{PORT}"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROME") or None)
        page = browser.new_page(viewport={"width": 1440, "height": 950})
        page.set_default_timeout(8000)
        page.goto(base + "/login")
        page.fill("input[name=username]", "admin")
        page.fill("input[name=password]", "adminpass")
        page.click("button.btn")
        page.wait_for_url("**/pos*")
        tile = lambda n: page.locator(f"#grid .tile:has(.t-name:text-is('{n}'))")

        def shelf():
            page.goto(f"{base}/pos?cat={cat}")
            page.wait_for_selector("#grid .tile")

        def cart():
            page.wait_for_timeout(DELAY * 4 + 400)
            page.goto(base + "/pos")
            return dict(zip(page.locator(".l-name").all_text_contents(), map(int, page.locator(".qn").all_text_contents())))

        shelf()
        for n in NAMES:
            tile(n).click()
            page.wait_for_timeout(120)
        got = cart()
        chk(got == {n: 1 for n in NAMES}, "six products tapped quickly all reach the cart", got)
        shelf()
        for _ in range(5):
            page.locator(".line .qbtn[title='One more']").first.dispatch_event("click")
            page.wait_for_timeout(120)
        got = cart()
        chk(sum(got.values()) == 11, "+ pressed five times adds five", got)
        shelf()
        tile("SSD").click()
        page.wait_for_timeout(20)
        page.locator(".line:has(.l-name:text-is('SSD')) .qbtn.x").dispatch_event("click")
        page.wait_for_timeout(20)
        tile("SSD").click()
        got = cart()
        chk(got.get("SSD") == 1, "add, remove, add again happen in that order", got)
        had = got.get("RAM", 0)
        shelf()
        tile("RAM").click()                 # and straight on to looking for the next thing
        page.locator("#pos-q").press_sequentially("cpu", delay=10)
        got = cart()
        chk(got.get("RAM") == had + 1, "an item tapped just before typing a search stays in the cart", got)
        # the menu fetches a page while the pointer rests on its link; it must not show an old cart
        shelf()
        menu = lambda href: page.locator(f".drawer-links a[href='{href}']").first
        for href in ("/pos", "/sales"):
            page.click("#menu-btn")
            menu(href).hover()
            page.wait_for_timeout(700 + DELAY)
            page.keyboard.press("Escape")
            page.wait_for_timeout(400)
        before = sum(got.values())
        for _ in range(2):
            tile("PSU").click()
            page.wait_for_timeout(DELAY + 200)
        page.click("#menu-btn")
        menu("/pos").click()
        page.wait_for_load_state("load")
        page.wait_for_timeout(300)
        seen = sum(map(int, page.locator(".qn").all_text_contents()))
        chk(seen == before + 2, "opening the till from the menu shows the cart as it is now", (before, seen))
        shelf()
        tile("GPU").click()
        page.locator(".paybar label.btn.big").click()
        page.wait_for_timeout(DELAY * 3 + 300)
        goods, due = page.text_content("#t-goods"), page.text_content("#ps-due-amt")
        chk(page.is_checked("#pay-modal") and due == goods, "payment opened while an item is arriving shows the new total", (goods, due))
        # a sale made after the sales link was hovered is on the list
        shelf()
        page.click("#menu-btn")
        menu("/sales").hover()
        page.wait_for_timeout(700 + DELAY)
        page.keyboard.press("Escape")
        page.evaluate("""async () => { const h = {'X-CSRF-Token': document.querySelector('input[name=csrf]').value};
            await fetch('/pos/pay/exact', {method: 'POST', headers: h, body: new URLSearchParams({method: 'cash'})}); }""")
        page.goto(base + "/pos")
        page.evaluate("document.querySelector('form[action$=\"/pos/checkout\"]').submit()")
        page.wait_for_url("**/sales/1*")
        page.click("#menu-btn")
        menu("/sales").click()
        page.wait_for_url("**/sales")
        chk("SALE-00001" in page.content(), "the sales list shows the sale just made")
        browser.close()
finally:
    server.terminate()
    server.wait()
print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
